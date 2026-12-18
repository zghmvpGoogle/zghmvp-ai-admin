"""版本化业务标准化规则库服务（P2-03 / #338，Q28）。

支持项目级与全局可复用规则集（值映射 / 正则替换 / 文本归一化 / 复合规则）、不可变版本发布、
版本差异与业务口径变化解释以及严格按实时权限过滤的跨资产影响面分析。

不注册为 AI 工具：标准化规则集发布与删除直接影响下游画布、子流程与派生数据集的业务口径，仅由受控管理接口调用。
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, cast
from uuid import UUID, uuid4

import polars as pl
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.gateway import GatewayModel, InnerModelBuilder, resolve_scene_route
from app.ai.metering import classify_analysis_app_error, record_analysis_model_access
from app.ai.rule_recommend import (
    RuleRecommendEncodedContext,
    RuleRecommendTurn,
    RuleRecommendValueSample,
    run_rule_recommend,
    validate_rule_recommend_prompt_version,
)
from app.auth import TenantAuditAction, TenantContext, write_tenant_audit
from app.auth.analysis_access import (
    EffectiveDatasetAccess,
    RowScopeFilterGroup,
    access_covers_baseline,
    evaluate_dataset_access,
    evaluate_project_access,
    intersect_dataset_access,
    list_accessible_project_ids,
)
from app.auth.authorization import align_read_grants_to_snapshot, refresh_tenant_grants
from app.auth.guard import UtcClock, enter_tenant_write_guard, read_clock, verify_live_tenant_session
from app.auth.object_access import check_object_access
from app.auth.permissions import (
    AI_ASSISTANT_USE,
    ANALYSIS_CANVAS_MANAGE,
    ANALYSIS_CANVAS_READ,
    ANALYSIS_DATASET_MANAGE,
    ANALYSIS_DATASET_READ,
)
from app.auth.tenant_audit import TenantAuditActorType, TenantAuditOutcome
from app.core.config_store import ensure_tenant_config_loaded
from app.core.errors import AppError, ErrorCode
from app.core.redaction import is_sensitive_key, redact_text
from app.core.secret_box import SecretBox
from app.core.settings import Settings
from app.db.ai_enums import AiScene
from app.db.platform.ai import AiModel, AiProvider
from app.db.tenant.analysis import (
    AnalysisCanvas,
    AnalysisDataset,
    AnalysisDerivedSnapshot,
    AnalysisReport,
    AnalysisReportSnapshot,
    AnalysisRuleKind,
    AnalysisRuleSet,
    AnalysisRuleVersion,
    AnalysisSubflow,
    DatasetModelAccessLevel,
)
from app.modules.analysis import phase2_assets_schemas as p2
from app.modules.analysis import schemas as dto
from app.modules.analysis.model_access import (
    SourceAccessInput,
    ensure_model_target_authorized,
    min_model_access_level,
    read_tenant_allowed_model_access_levels,
)
from app.modules.analysis.model_payloads import SAMPLE_MAX_BYTES, build_sanitized_row_slice
from app.modules.analysis.validation import (
    DATASET_OBJECT,
    _load,
    all_columns_for_definition,
    canvas_access,
    dataset_input_versions,
    has_permission,
    require_permission,
)
from app.modules.analysis.versions_service import (
    check_dependencies_authorized,
    extract_dataset_ids_from_definition,
    extract_rule_versions_from_definition,
    merge_rule_versions_maps,
    parse_rule_versions_map,
)
from app.tenancy import TenantEnginePool, open_tenant_session


def _require_any_permission(ctx: TenantContext, permissions: tuple[str, ...], message: str) -> str:
    if ctx.is_support_session or ctx.is_service_account:
        raise AppError(ErrorCode.PERMISSION_DENIED, message)
    for perm in permissions:
        if has_permission(ctx, perm):
            if ctx.grants.raw.delegation_layers:
                ctx.delegation_tracker.record(ctx.grants.raw.delegations_used_for_permission_anywhere(perm))
            return perm
    raise AppError(ErrorCode.PERMISSION_DENIED, message)


def _has_rule_write_perm(ctx: TenantContext) -> bool:
    return (
        (not ctx.is_support_session)
        and (not ctx.is_service_account)
        and (has_permission(ctx, ANALYSIS_DATASET_MANAGE) or has_permission(ctx, ANALYSIS_CANVAS_MANAGE))
    )


def _normalize_rules(
    rule_kind: AnalysisRuleKind,
    entries: Sequence[p2.StandardizationRuleEntry],
) -> tuple[list[dict[str, Any]], str]:
    """强校验并规范化规则条目，计算确定性 rules_sha256。"""
    if not entries:
        raise AppError(ErrorCode.VALIDATION_FAILED, "规则集至少须包含一条有效规则")

    normalized: list[dict[str, Any]] = []
    seen_rule_ids: set[str] = set()
    for idx, entry in enumerate(entries, start=1):
        if entry.rule_id is not None:
            if entry.rule_id in seen_rule_ids:
                raise AppError(ErrorCode.VALIDATION_FAILED, f"存在重复的规则标识：{entry.rule_id}")
            seen_rule_ids.add(entry.rule_id)

        if entry.kind is not None:
            effective_kind = entry.kind
        elif rule_kind is not AnalysisRuleKind.COMPOSITE:
            effective_kind = rule_kind.value
        else:
            raise AppError(ErrorCode.VALIDATION_FAILED, f"第 {idx} 条复合规则必须显式指定规则类型")

        if rule_kind is not AnalysisRuleKind.COMPOSITE and effective_kind != rule_kind.value:
            raise AppError(ErrorCode.VALIDATION_FAILED, f"第 {idx} 条规则类型与规则集类型不一致")

        if effective_kind == "value_mapping":
            terms: list[str] = []
            if entry.source is not None:
                terms.append(entry.source)
            if entry.sources:
                terms.extend(entry.sources)
            unique_terms = list(dict.fromkeys(terms))
            if not unique_terms or entry.target is None:
                raise AppError(ErrorCode.VALIDATION_FAILED, f"第 {idx} 条值映射规则必须提供源取值与目标标准值")
            if entry.pattern is not None or entry.operation is not None:
                raise AppError(ErrorCode.VALIDATION_FAILED, f"第 {idx} 条值映射规则不能混用正则或归一化字段")
            canonical_entry = entry.model_copy(
                update={
                    "kind": "value_mapping",
                    "source": unique_terms[0] if len(unique_terms) == 1 else None,
                    "sources": unique_terms if len(unique_terms) > 1 else None,
                }
            )
        elif effective_kind == "regex_replace":
            if not entry.pattern or entry.replacement is None:
                raise AppError(ErrorCode.VALIDATION_FAILED, f"第 {idx} 条正则替换规则必须提供表达式与替换文本")
            try:
                re.compile(entry.pattern)
            except re.error as exc:
                raise AppError(ErrorCode.VALIDATION_FAILED, f"第 {idx} 条正则表达式语法无效") from exc
            if entry.source is not None or entry.sources is not None or entry.operation is not None:
                raise AppError(ErrorCode.VALIDATION_FAILED, f"第 {idx} 条正则替换规则不能混用值映射或归一化字段")
            canonical_entry = entry.model_copy(update={"kind": "regex_replace"})
        else:
            if entry.operation is None:
                raise AppError(ErrorCode.VALIDATION_FAILED, f"第 {idx} 条归一化规则必须指定归一化算子")
            if entry.source is not None or entry.sources is not None or entry.pattern is not None:
                raise AppError(ErrorCode.VALIDATION_FAILED, f"第 {idx} 条归一化规则不能混用值映射或正则字段")
            canonical_entry = entry.model_copy(update={"kind": "normalize"})

        normalized.append(canonical_entry.model_dump(mode="json", exclude_none=True))

    encoded = json.dumps(normalized, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return normalized, hashlib.sha256(encoded).hexdigest()


def _parse_stored_rules(raw_rules: Sequence[Mapping[str, Any]]) -> list[p2.StandardizationRuleEntry]:
    return [p2.StandardizationRuleEntry.model_validate(item) for item in raw_rules]


def _can_edit_rule_set_sync(
    ctx: TenantContext,
    rule_set: AnalysisRuleSet,
    *,
    project_can_edit: bool,
) -> bool:
    if not _has_rule_write_perm(ctx):
        return False
    if rule_set.project_id is not None:
        return project_can_edit
    return rule_set.owner_employee_id == ctx.employee_id or has_permission(ctx, ANALYSIS_CANVAS_MANAGE)


def _version_to_item(row: AnalysisRuleVersion) -> p2.RuleVersionItem:
    return p2.RuleVersionItem(
        id=row.id,
        rule_set_id=row.rule_set_id,
        version_no=row.version_no,
        change_note=row.change_note,
        rules=_parse_stored_rules(row.rules_json or []),
        rules_sha256=row.rules_sha256,
        published_by_employee_id=row.published_by_employee_id,
        created_at=row.created_at,
    )


async def list_rule_sets(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    project_id: UUID | None = None,
    standalone_only: bool = False,
) -> p2.RuleSetList:
    """列出当前用户有权查看的版本化标准化规则集（按项目与全局范围严格隔离）。"""
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
    _require_any_permission(ctx, (ANALYSIS_CANVAS_READ, ANALYSIS_DATASET_READ), "无权查看标准化规则集")

    if project_id is not None and standalone_only:
        raise AppError(ErrorCode.VALIDATION_FAILED, "不能同时按项目与全局范围筛选规则集")

    can_create = _has_rule_write_perm(ctx)
    if project_id is not None:
        proj = await evaluate_project_access(db, ctx=ctx, project_id=project_id)
        if not proj.can_read:
            raise AppError(ErrorCode.NOT_FOUND, "分析项目不存在")
        can_create = can_create and proj.can_edit_assets

    accessible_projects = await list_accessible_project_ids(db, ctx=ctx)

    stmt = sa.select(AnalysisRuleSet).order_by(AnalysisRuleSet.updated_at.desc(), AnalysisRuleSet.id.asc())
    if project_id is not None:
        stmt = stmt.where(AnalysisRuleSet.project_id == project_id)
    elif standalone_only:
        stmt = stmt.where(AnalysisRuleSet.project_id.is_(None))
    rows = (await db.scalars(stmt)).all()

    visible_rows = [row for row in rows if row.project_id is None or row.project_id in accessible_projects]
    latest_by_set: dict[UUID, AnalysisRuleVersion] = {}
    if visible_rows:
        set_ids = [r.id for r in visible_rows]
        ver_rows = (
            await db.scalars(
                sa.select(AnalysisRuleVersion)
                .where(AnalysisRuleVersion.rule_set_id.in_(set_ids))
                .order_by(AnalysisRuleVersion.version_no.desc())
            )
        ).all()
        for vr in ver_rows:
            if vr.rule_set_id not in latest_by_set:
                latest_by_set[vr.rule_set_id] = vr

    proj_edit_cache: dict[UUID, bool] = {}
    items: list[p2.RuleSetItem] = []
    for row in visible_rows:
        proj_can_edit = False
        if row.project_id is not None:
            if row.project_id not in proj_edit_cache:
                proj_edit_cache[row.project_id] = (
                    await evaluate_project_access(db, ctx=ctx, project_id=row.project_id)
                ).can_edit_assets
            proj_can_edit = proj_edit_cache[row.project_id]
        latest = latest_by_set.get(row.id)
        items.append(
            p2.RuleSetItem(
                id=row.id,
                project_id=row.project_id,
                name=row.name,
                description=row.description,
                rule_kind=AnalysisRuleKind(row.rule_kind),
                latest_version=row.latest_version,
                version=row.version,
                owner_employee_id=row.owner_employee_id,
                can_edit=_can_edit_rule_set_sync(ctx, row, project_can_edit=proj_can_edit),
                latest_rules_sha256=latest.rules_sha256 if latest else None,
                latest_rules=_parse_stored_rules(latest.rules_json) if latest else [],
                versions=[],
                created_at=row.created_at,
                updated_at=row.updated_at,
            )
        )
    return p2.RuleSetList(items=items, can_create=can_create)


async def _load_readable_rule_set(
    ctx: TenantContext,
    db: AsyncSession,
    rule_set_id: UUID,
) -> tuple[AnalysisRuleSet, bool]:
    _require_any_permission(ctx, (ANALYSIS_CANVAS_READ, ANALYSIS_DATASET_READ), "无权查看标准化规则集")
    row = await db.get(AnalysisRuleSet, rule_set_id)
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "标准化规则集不存在")
    proj_can_edit = False
    if row.project_id is not None:
        proj = await evaluate_project_access(db, ctx=ctx, project_id=row.project_id)
        if not proj.can_read:
            raise AppError(ErrorCode.NOT_FOUND, "标准化规则集不存在")
        proj_can_edit = proj.can_edit_assets
    return row, proj_can_edit


async def get_rule_set(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    rule_set_id: UUID,
) -> p2.RuleSetItem:
    """获取单个标准化规则集详情及其全部历史不可变版本列表。"""
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
    row, proj_can_edit = await _load_readable_rule_set(ctx, db, rule_set_id)

    ver_rows = (
        await db.scalars(
            sa.select(AnalysisRuleVersion)
            .where(AnalysisRuleVersion.rule_set_id == row.id)
            .order_by(AnalysisRuleVersion.version_no.desc())
        )
    ).all()
    versions = [_version_to_item(vr) for vr in ver_rows]
    latest = versions[0] if versions else None
    return p2.RuleSetItem(
        id=row.id,
        project_id=row.project_id,
        name=row.name,
        description=row.description,
        rule_kind=AnalysisRuleKind(row.rule_kind),
        latest_version=row.latest_version,
        version=row.version,
        owner_employee_id=row.owner_employee_id,
        can_edit=_can_edit_rule_set_sync(ctx, row, project_can_edit=proj_can_edit),
        latest_rules_sha256=latest.rules_sha256 if latest else None,
        latest_rules=latest.rules if latest else [],
        versions=versions,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


async def create_rule_set(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    payload: p2.RuleSetCreate,
    clock: UtcClock,
) -> p2.RuleSetChange:
    """创建标准化规则集并发布首版不可变规则快照 v1，写入租户审计。"""
    ctx = (await enter_tenant_write_guard(ctx, platform, db, required_permission=None, clock=clock)).ctx
    actor_account_id = ctx.require_human_account_id("标准化规则集仅供员工管理")
    _require_any_permission(
        ctx,
        (ANALYSIS_DATASET_MANAGE, ANALYSIS_CANVAS_MANAGE),
        "管理标准化规则集需要数据集或画布管理权限",
    )

    if payload.project_id is not None:
        proj = await evaluate_project_access(db, ctx=ctx, project_id=payload.project_id)
        if not proj.can_read:
            raise AppError(ErrorCode.NOT_FOUND, "分析项目不存在")
        if not proj.can_edit_assets:
            raise AppError(ErrorCode.PERMISSION_DENIED, "当前项目角色或归档状态不允许创建标准化规则集")

    normalized_rules, rules_sha256 = _normalize_rules(payload.rule_kind, payload.rules)
    now = read_clock(clock)
    rule_set = AnalysisRuleSet(
        id=uuid4(),
        project_id=payload.project_id,
        name=payload.name.strip(),
        description=payload.description,
        rule_kind=payload.rule_kind.value,
        latest_version=1,
        version=1,
        owner_employee_id=ctx.employee_id,
        created_at=now,
        updated_at=now,
    )
    db.add(rule_set)
    await db.flush()

    first_version = AnalysisRuleVersion(
        id=uuid4(),
        rule_set_id=rule_set.id,
        version_no=1,
        change_note=payload.change_note or "初始规则版本 v1",
        rules_json=normalized_rules,
        rules_sha256=rules_sha256,
        published_by_employee_id=ctx.employee_id,
        created_at=now,
    )
    db.add(first_version)
    await db.flush()

    await write_tenant_audit(
        db,
        action=TenantAuditAction.ANALYSIS_RULE_SET_WRITE,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=actor_account_id,
        actor_employee_id=ctx.employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="analysis_rule_set",
        target_id=rule_set.id,
        detail={
            "rule_set_id": str(rule_set.id),
            "rule_version": 1,
            "operation": "create",
            "name": rule_set.name,
        },
    )
    await db.commit()
    return p2.RuleSetChange(
        id=rule_set.id,
        version=rule_set.version,
        latest_version=rule_set.latest_version,
        rules_sha256=rules_sha256,
    )


async def _lock_writable_rule_set(
    ctx: TenantContext,
    db: AsyncSession,
    *,
    rule_set_id: UUID,
    expected_version: int,
) -> AnalysisRuleSet:
    row = await db.get(AnalysisRuleSet, rule_set_id, with_for_update=True)
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "标准化规则集不存在")
    if row.project_id is not None:
        proj = await evaluate_project_access(db, ctx=ctx, project_id=row.project_id)
        if not proj.can_read:
            raise AppError(ErrorCode.NOT_FOUND, "标准化规则集不存在")
        if not proj.can_edit_assets:
            raise AppError(ErrorCode.PERMISSION_DENIED, "当前项目角色或归档状态不允许修改标准化规则集")
    elif row.owner_employee_id != ctx.employee_id and not has_permission(ctx, ANALYSIS_CANVAS_MANAGE):
        raise AppError(ErrorCode.PERMISSION_DENIED, "仅规则集所有者或画布管理员可修改全局标准化规则集")

    if row.version != expected_version:
        raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "标准化规则集已变更，请刷新后重试")
    return row


async def publish_rule_version(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    rule_set_id: UUID,
    payload: p2.RuleVersionPublish,
    clock: UtcClock,
) -> p2.RuleSetChange:
    """校验乐观锁并发布新的不可变规则版本（递增 latest_version 与 version）并写审计。"""
    ctx = (await enter_tenant_write_guard(ctx, platform, db, required_permission=None, clock=clock)).ctx
    actor_account_id = ctx.require_human_account_id("标准化规则集仅供员工管理")
    _require_any_permission(
        ctx,
        (ANALYSIS_DATASET_MANAGE, ANALYSIS_CANVAS_MANAGE),
        "管理标准化规则集需要数据集或画布管理权限",
    )

    row = await _lock_writable_rule_set(ctx, db, rule_set_id=rule_set_id, expected_version=payload.expected_version)
    rule_kind = AnalysisRuleKind(row.rule_kind)
    normalized_rules, rules_sha256 = _normalize_rules(rule_kind, payload.rules)

    now = read_clock(clock)
    next_rule_ver = row.latest_version + 1
    row.latest_version = next_rule_ver
    row.version += 1
    if payload.name is not None:
        row.name = payload.name.strip()
    if "description" in payload.model_fields_set:
        row.description = payload.description
    row.updated_at = now

    new_version = AnalysisRuleVersion(
        id=uuid4(),
        rule_set_id=row.id,
        version_no=next_rule_ver,
        change_note=payload.change_note,
        rules_json=normalized_rules,
        rules_sha256=rules_sha256,
        published_by_employee_id=ctx.employee_id,
        created_at=now,
    )
    db.add(new_version)
    await db.flush()

    await write_tenant_audit(
        db,
        action=TenantAuditAction.ANALYSIS_RULE_SET_WRITE,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=actor_account_id,
        actor_employee_id=ctx.employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="analysis_rule_set",
        target_id=row.id,
        detail={
            "rule_set_id": str(row.id),
            "rule_version": next_rule_ver,
            "operation": "publish",
            "name": row.name,
        },
    )
    await db.commit()
    return p2.RuleSetChange(
        id=row.id,
        version=row.version,
        latest_version=row.latest_version,
        rules_sha256=rules_sha256,
    )


async def delete_rule_set(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    rule_set_id: UUID,
    expected_version: int,
    clock: UtcClock,
) -> p2.RuleSetChange:
    """删除标准化规则集及其不可变版本记录并写审计。"""
    ctx = (await enter_tenant_write_guard(ctx, platform, db, required_permission=None, clock=clock)).ctx
    actor_account_id = ctx.require_human_account_id("标准化规则集仅供员工管理")
    _require_any_permission(
        ctx,
        (ANALYSIS_DATASET_MANAGE, ANALYSIS_CANVAS_MANAGE),
        "管理标准化规则集需要数据集或画布管理权限",
    )

    row = await _lock_writable_rule_set(ctx, db, rule_set_id=rule_set_id, expected_version=expected_version)
    latest_sha = await db.scalar(
        sa.select(AnalysisRuleVersion.rules_sha256)
        .where(AnalysisRuleVersion.rule_set_id == row.id, AnalysisRuleVersion.version_no == row.latest_version)
        .limit(1)
    )
    deleted_id = row.id
    deleted_ver = row.version
    deleted_latest = row.latest_version
    deleted_name = row.name

    await db.delete(row)
    await db.flush()

    await write_tenant_audit(
        db,
        action=TenantAuditAction.ANALYSIS_RULE_SET_WRITE,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=actor_account_id,
        actor_employee_id=ctx.employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="analysis_rule_set",
        target_id=deleted_id,
        detail={
            "rule_set_id": str(deleted_id),
            "rule_version": deleted_latest,
            "operation": "delete",
            "name": deleted_name,
        },
    )
    await db.commit()
    return p2.RuleSetChange(
        id=deleted_id,
        version=deleted_ver,
        latest_version=deleted_latest,
        rules_sha256=latest_sha or ("0" * 64),
    )


def _rule_entry_key(entry: p2.StandardizationRuleEntry, fallback_kind: p2.RuleEntryKind) -> str:
    kind = entry.kind or fallback_kind
    if entry.rule_id:
        return f"id:{entry.rule_id}"
    if kind == "value_mapping":
        if entry.sources:
            terms = sorted(t.lower() if not entry.case_sensitive else t for t in entry.sources)
            return f"map:{'|'.join(terms)}"
        src = entry.source or ""
        return f"map:{src.lower() if not entry.case_sensitive else src}"
    if kind == "regex_replace":
        return f"regex:{entry.pattern or ''}"
    return f"norm:{entry.operation or ''}:{entry.priority}"


def _format_source_label(entry: p2.StandardizationRuleEntry) -> str:
    if entry.sources:
        return " / ".join(entry.sources)
    return entry.source or ""


def _explain_rule_change(
    change_type: str,
    kind: p2.RuleEntryKind,
    before: p2.StandardizationRuleEntry | None,
    after: p2.StandardizationRuleEntry | None,
) -> str:
    if change_type == "added" and after is not None:
        if kind == "value_mapping":
            return f"新增值映射：将「{_format_source_label(after)}」归入标准口径「{after.target}」"
        if kind == "regex_replace":
            return f"新增正则替换：匹配「{after.pattern}」替换为「{after.replacement}」"
        return f"新增文本归一化：执行「{after.operation}」"
    if change_type == "removed" and before is not None:
        if kind == "value_mapping":
            return f"删除值映射：不再将「{_format_source_label(before)}」归入「{before.target}」"
        if kind == "regex_replace":
            return f"删除正则替换：移除模式「{before.pattern}」"
        return f"删除文本归一化：移除「{before.operation}」"
    if before is not None and after is not None:
        if kind == "value_mapping":
            if before.target != after.target:
                return f"值映射「{_format_source_label(after)}」目标口径由「{before.target}」变更为「{after.target}」"
            if _format_source_label(before) != _format_source_label(after):
                return (
                    f"值映射目标「{after.target}」的覆盖源取值由"
                    f"「{_format_source_label(before)}」变更为「{_format_source_label(after)}」"
                )
            return f"值映射「{_format_source_label(after)}」属性（大小写/优先级/备注）已调整"
        if kind == "regex_replace":
            return f"正则替换「{after.pattern}」替换结果由「{before.replacement}」变更为「{after.replacement}」"
        return f"文本归一化「{after.operation}」参数已调整"
    return "规则条目已变更"


def _index_rules(
    entries: Sequence[p2.StandardizationRuleEntry],
    fallback_kind: p2.RuleEntryKind,
) -> dict[str, tuple[p2.RuleEntryKind, p2.StandardizationRuleEntry]]:
    indexed: dict[str, tuple[p2.RuleEntryKind, p2.StandardizationRuleEntry]] = {}
    counts: dict[str, int] = {}
    for entry in entries:
        kind: p2.RuleEntryKind = entry.kind or fallback_kind
        base_key = _rule_entry_key(entry, fallback_kind)
        idx = counts.get(base_key, 0)
        counts[base_key] = idx + 1
        key = base_key if idx == 0 else f"{base_key}#{idx}"
        indexed[key] = (kind, entry)
    return indexed


async def diff_rule_versions(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    rule_set_id: UUID,
    from_version: int,
    to_version: int,
) -> p2.RuleVersionDiff:
    """精确对比标准化规则集两个版本间的规则增删改与业务口径变化摘要。"""
    if from_version < 1 or to_version < 1:
        raise AppError(ErrorCode.VALIDATION_FAILED, "规则版本号必须为正整数")
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
    rule_set, _ = await _load_readable_rule_set(ctx, db, rule_set_id)

    ver_rows = (
        await db.scalars(
            sa.select(AnalysisRuleVersion).where(
                AnalysisRuleVersion.rule_set_id == rule_set.id,
                AnalysisRuleVersion.version_no.in_({from_version, to_version}),
            )
        )
    ).all()
    by_ver = {vr.version_no: vr for vr in ver_rows}
    from_row = by_ver.get(from_version)
    to_row = by_ver.get(to_version)
    if from_row is None:
        raise AppError(ErrorCode.NOT_FOUND, f"规则版本 v{from_version} 不存在")
    if to_row is None:
        raise AppError(ErrorCode.NOT_FOUND, f"规则版本 v{to_version} 不存在")

    fallback_kind: p2.RuleEntryKind
    if rule_set.rule_kind == AnalysisRuleKind.REGEX_REPLACE.value:
        fallback_kind = "regex_replace"
    elif rule_set.rule_kind == AnalysisRuleKind.NORMALIZE.value:
        fallback_kind = "normalize"
    else:
        fallback_kind = "value_mapping"
    from_map = _index_rules(_parse_stored_rules(from_row.rules_json or []), fallback_kind)
    to_map = _index_rules(_parse_stored_rules(to_row.rules_json or []), fallback_kind)

    added: list[p2.RuleEntryDiffItem] = []
    removed: list[p2.RuleEntryDiffItem] = []
    modified: list[p2.RuleEntryDiffItem] = []

    for key in sorted(set(from_map) | set(to_map)):
        before_pair = from_map.get(key)
        after_pair = to_map.get(key)
        if before_pair is None and after_pair is not None:
            kind, after_entry = after_pair
            added.append(
                p2.RuleEntryDiffItem(
                    key=key,
                    kind=kind,
                    change_type="added",
                    after=after_entry,
                    explanation=_explain_rule_change("added", kind, None, after_entry),
                )
            )
        elif after_pair is None and before_pair is not None:
            kind, before_entry = before_pair
            removed.append(
                p2.RuleEntryDiffItem(
                    key=key,
                    kind=kind,
                    change_type="removed",
                    before=before_entry,
                    explanation=_explain_rule_change("removed", kind, before_entry, None),
                )
            )
        elif before_pair is not None and after_pair is not None:
            _, before_entry = before_pair
            kind, after_entry = after_pair
            if before_entry.model_dump(mode="json", exclude_none=True) != after_entry.model_dump(
                mode="json", exclude_none=True
            ):
                modified.append(
                    p2.RuleEntryDiffItem(
                        key=key,
                        kind=kind,
                        change_type="modified",
                        before=before_entry,
                        after=after_entry,
                        explanation=_explain_rule_change("modified", kind, before_entry, after_entry),
                    )
                )

    total_changes = len(added) + len(removed) + len(modified)
    if total_changes == 0:
        impact_summary = f"规则集「{rule_set.name}」v{from_version} → v{to_version} 无规则条目变化"
    else:
        highlights = [item.explanation for item in (*modified, *added, *removed)[:5]]
        tail = "……" if total_changes > 5 else ""
        impact_summary = (
            f"规则集「{rule_set.name}」v{from_version} → v{to_version} 共变更 {total_changes} 条"
            f"（新增 {len(added)}、修改 {len(modified)}、删除 {len(removed)}）：" + "；".join(highlights) + tail
        )

    return p2.RuleVersionDiff(
        rule_set_id=rule_set.id,
        rule_set_name=rule_set.name,
        from_version=from_version,
        to_version=to_version,
        rules_sha256_equal=(from_row.rules_sha256 == to_row.rules_sha256),
        from_rules_sha256=from_row.rules_sha256,
        to_rules_sha256=to_row.rules_sha256,
        from_change_note=from_row.change_note,
        to_change_note=to_row.change_note,
        added=added,
        removed=removed,
        modified=modified,
        impact_summary=impact_summary,
    )


def _extract_subflow_ids_from_definition(definition: Mapping[str, Any]) -> set[UUID]:
    nodes = definition.get("nodes")
    if not isinstance(nodes, list):
        return set()
    ids: set[UUID] = set()
    for node in nodes:
        if not isinstance(node, Mapping) or node.get("type") != "subflow":
            continue
        cfg = node.get("config")
        if not isinstance(cfg, Mapping):
            continue
        raw_id = cfg.get("subflow_id")
        if raw_id is None:
            continue
        try:
            ids.add(UUID(str(raw_id)))
        except ValueError:
            continue
    return ids


async def explain_rule_impact(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    rule_set_id: UUID,
) -> p2.RuleImpactReport:
    """查询当前用户有权查看且引用了该规则集的画布、子流程、派生数据集与报告清单（绝不泄露私有项目资产）。"""
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
    rule_set, _ = await _load_readable_rule_set(ctx, db, rule_set_id)

    rule_id_str = str(rule_set.id)
    accessible_projects = await list_accessible_project_ids(db, ctx=ctx)

    def _proj_visible(pid: UUID | None) -> bool:
        return pid is None or pid in accessible_projects

    # 1. 受影响的可见子流程
    subflow_rows = (
        await db.scalars(
            sa.select(AnalysisSubflow).order_by(AnalysisSubflow.updated_at.desc(), AnalysisSubflow.id.asc())
        )
    ).all()
    affected_subflows: list[p2.RuleImpactAssetRef] = []
    visible_subflow_rule_versions: dict[UUID, list[int]] = {}
    for sf in subflow_rows:
        if not _proj_visible(sf.project_id):
            continue
        sf_rules = merge_rule_versions_maps(
            parse_rule_versions_map(sf.rule_versions, field_name="subflow.rule_versions"),
            extract_rule_versions_from_definition(sf.definition),
        )
        if rule_id_str in sf_rules:
            vers = sf_rules[rule_id_str]
            visible_subflow_rule_versions[sf.id] = vers
            affected_subflows.append(
                p2.RuleImpactAssetRef(
                    asset_type="subflow",
                    asset_id=sf.id,
                    name=sf.name,
                    project_id=sf.project_id,
                    referenced_versions=vers,
                    outdated=any(v < rule_set.latest_version for v in vers),
                )
            )

    # 2. 受影响的可见画布（直接 standardize 引用或嵌入受影响子流程）
    canvas_rows = (
        await db.scalars(sa.select(AnalysisCanvas).order_by(AnalysisCanvas.updated_at.desc(), AnalysisCanvas.id.asc()))
    ).all()
    affected_canvases: list[p2.RuleImpactAssetRef] = []
    visible_affected_canvas_versions: dict[UUID, list[int]] = {}
    for canvas in canvas_rows:
        if not _proj_visible(canvas.project_id):
            continue
        c_access = await canvas_access(ctx, db, canvas)
        if not c_access.can_view:
            continue
        dep_ids = extract_dataset_ids_from_definition(canvas.definition) | canvas.dataset_ids
        if not await check_dependencies_authorized(ctx, db, dep_ids, project_id=canvas.project_id):
            continue

        direct_rules = extract_rule_versions_from_definition(canvas.definition)
        vers_set: set[int] = set(direct_rules.get(rule_id_str, ()))
        for sf_id in _extract_subflow_ids_from_definition(canvas.definition):
            vers_set.update(visible_subflow_rule_versions.get(sf_id, ()))

        if vers_set:
            sorted_vers = sorted(vers_set)
            visible_affected_canvas_versions[canvas.id] = sorted_vers
            affected_canvases.append(
                p2.RuleImpactAssetRef(
                    asset_type="canvas",
                    asset_id=canvas.id,
                    name=canvas.name,
                    project_id=canvas.project_id,
                    referenced_versions=sorted_vers,
                    outdated=any(v < rule_set.latest_version for v in sorted_vers),
                )
            )

    # 3. 受影响的可见派生数据集
    derived_snap_rows = (
        await db.scalars(
            sa.select(AnalysisDerivedSnapshot).order_by(
                AnalysisDerivedSnapshot.dataset_id.asc(),
                AnalysisDerivedSnapshot.snapshot_version.desc(),
            )
        )
    ).all()
    latest_snap_by_ds: dict[UUID, AnalysisDerivedSnapshot] = {}
    for snap in derived_snap_rows:
        if snap.dataset_id not in latest_snap_by_ds:
            latest_snap_by_ds[snap.dataset_id] = snap

    affected_derived: list[p2.RuleImpactAssetRef] = []
    if latest_snap_by_ds and has_permission(ctx, ANALYSIS_DATASET_READ):
        ds_rows = (
            await db.scalars(
                sa.select(AnalysisDataset)
                .where(AnalysisDataset.id.in_(list(latest_snap_by_ds)))
                .order_by(AnalysisDataset.name.asc(), AnalysisDataset.id.asc())
            )
        ).all()
        for ds in ds_rows:
            if not _proj_visible(ds.project_id):
                continue
            snap = latest_snap_by_ds[ds.id]
            lineage = snap.lineage_json if isinstance(snap.lineage_json, Mapping) else {}
            raw_rv = (
                parse_rule_versions_map(
                    lineage["rule_versions"], field_name="derived_snapshot.lineage_json.rule_versions"
                )
                if "rule_versions" in lineage
                else {}
            )
            vers_set = set(raw_rv.get(rule_id_str, ()))
            if snap.source_canvas_id is not None and snap.source_canvas_id in visible_affected_canvas_versions:
                vers_set.update(visible_affected_canvas_versions[snap.source_canvas_id])
            if not vers_set:
                continue

            raw_derived = ds.definition.get("derived") if isinstance(ds.definition, Mapping) else None
            raw_cols = raw_derived.get("columns") if isinstance(raw_derived, Mapping) else None
            all_cols = list(raw_cols) if isinstance(raw_cols, Mapping) else []
            ds_access = await evaluate_dataset_access(
                db,
                ctx=ctx,
                dataset=ds,
                target_project_id=ds.project_id,
                required_operation="read",
                all_columns=all_cols,
            )
            if not ds_access.allowed:
                continue
            sorted_vers = sorted(vers_set)
            affected_derived.append(
                p2.RuleImpactAssetRef(
                    asset_type="derived_dataset",
                    asset_id=ds.id,
                    name=ds.name,
                    project_id=ds.project_id,
                    referenced_versions=sorted_vers,
                    outdated=any(v < rule_set.latest_version for v in sorted_vers),
                )
            )

    # 4. 受影响的可见分析报告（含动态报告引用画布与静态快照证据中的规则版本）
    report_rows = (
        await db.scalars(sa.select(AnalysisReport).order_by(AnalysisReport.updated_at.desc(), AnalysisReport.id.asc()))
    ).all()
    snap_by_report: dict[UUID, AnalysisReportSnapshot] = {}
    if report_rows:
        r_snaps = (
            await db.scalars(
                sa.select(AnalysisReportSnapshot)
                .where(AnalysisReportSnapshot.report_id.in_([r.id for r in report_rows]))
                .order_by(AnalysisReportSnapshot.report_id.asc(), AnalysisReportSnapshot.publish_version.desc())
            )
        ).all()
        for rs in r_snaps:
            if rs.report_id not in snap_by_report:
                snap_by_report[rs.report_id] = rs

    from app.modules.analysis import reports_service

    report_caps = await reports_service.evaluate_reports_capabilities_batch(ctx, db, report_rows) if report_rows else {}

    affected_reports: list[p2.RuleImpactAssetRef] = []
    for report in report_rows:
        # BL-056：严格复用分析报告细粒度能力判定，独立私有报告不得因全局管理码泄露到规则影响清单。
        if not report_caps[report.id].can_view:
            continue

        vers_set = set()
        for raw_cid in report.canvas_ids or []:
            try:
                cid = UUID(str(raw_cid))
            except ValueError:
                continue
            vers_set.update(visible_affected_canvas_versions.get(cid, ()))

        r_snap = snap_by_report.get(report.id)
        if r_snap is not None and isinstance(r_snap.evidence_json, Mapping):
            ev_rv = r_snap.evidence_json.get("rule_versions")
            if isinstance(ev_rv, Mapping):
                if rule_id_str in ev_rv:
                    vers_set.update(
                        parse_rule_versions_map(
                            {rule_id_str: ev_rv[rule_id_str]},
                            field_name="report_snapshot.evidence_json.rule_versions",
                        ).get(rule_id_str, ())
                    )
                canvas_rv = ev_rv.get("canvas_rule_versions")
                if isinstance(canvas_rv, Mapping):
                    for per_canvas in canvas_rv.values():
                        vers_set.update(
                            parse_rule_versions_map(
                                per_canvas,
                                field_name="report_snapshot.evidence_json.rule_versions.canvas_rule_versions",
                            ).get(rule_id_str, ())
                        )
                brs = ev_rv.get("business_rule_sets")
                if isinstance(brs, Mapping) and rule_id_str in brs:
                    br_entry = brs[rule_id_str]
                    if not isinstance(br_entry, Mapping) or "versions" not in br_entry:
                        raise AppError(
                            ErrorCode.INTERNAL_ERROR,
                            "报告快照 business_rule_sets 缺少有效 versions 列表",
                            detail={"reason": "invalid_report_rule_versions", "rule_set_id": rule_id_str},
                        )
                    vers_set.update(
                        parse_rule_versions_map(
                            {rule_id_str: br_entry["versions"]},
                            field_name="report_snapshot.evidence_json.rule_versions.business_rule_sets",
                        ).get(rule_id_str, ())
                    )

        if vers_set:
            sorted_vers = sorted(vers_set)
            affected_reports.append(
                p2.RuleImpactAssetRef(
                    asset_type="report",
                    asset_id=report.id,
                    name=report.title,
                    project_id=report.project_id,
                    referenced_versions=sorted_vers,
                    outdated=any(v < rule_set.latest_version for v in sorted_vers),
                )
            )

    total = len(affected_canvases) + len(affected_subflows) + len(affected_derived) + len(affected_reports)
    return p2.RuleImpactReport(
        rule_set_id=rule_set.id,
        rule_set_name=rule_set.name,
        latest_version=rule_set.latest_version,
        canvases=affected_canvases,
        subflows=affected_subflows,
        derived_datasets=affected_derived,
        reports=affected_reports,
        total_visible_affected=total,
    )


_REDACTED_MARKER_RE = re.compile(r"\[(?:已脱敏|手机号|身份证号|邮箱|银行卡号)\]")


async def _record_rule_recommend_preflight_block(
    db: AsyncSession,
    *,
    run_id: UUID,
    account_id: UUID,
    employee_id: UUID,
    source_ids: Sequence[str],
    error: AppError,
    now: datetime,
    model_id: UUID | None = None,
    model_name: str | None = None,
    provider_code: str | None = None,
) -> None:
    """记录规则映射推荐在调用模型供应商前的权控/涉人/档位拦截（零外发、零计费）。"""
    recheck_res, denied_code = classify_analysis_app_error(error, is_fallback=False)
    await record_analysis_model_access(
        db,
        run_id=run_id,
        scene=AiScene.ANALYSIS_CHAT.value,
        access_scope="rule_recommend",
        canvas_id=None,
        task_id=None,
        conversation_id=None,
        account_id=account_id,
        employee_id=employee_id,
        attempt="preflight",
        request_no=0,
        provider_code=provider_code,
        model_id=model_id,
        model_name=model_name,
        effective_model_access_level="none",
        source_ids=list(source_ids),
        dispatched_to_provider=False,
        outcome="blocked",
        recheck_result=recheck_res,
        denied_reason=denied_code,
        now=now,
    )
    await write_tenant_audit(
        db,
        action=TenantAuditAction.AI_ANALYSIS_EGRESS,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=account_id,
        actor_employee_id=employee_id,
        target_type="ai_run",
        target_id=run_id,
        outcome=TenantAuditOutcome.DENIED,
        denied_reason=denied_code,
        detail={
            "run_id": str(run_id),
            "request_no": 0,
            "attempt": "preflight",
            "payload_bytes": 0,
            "catalog_count": 0,
            "fact_count": 0,
            "group_count": 0,
            "sample_row_count": 0,
            "issue_count": 0,
            "reservation_id": "",
            "status": "blocked",
            "effective_model_access_level": "none",
            "access_scope": "rule_recommend",
            "recheck_result": recheck_res,
            "denied_reason": denied_code,
            "dispatched_to_provider": False,
        },
    )
    await db.commit()


def _serialize_row_scope_group(group: RowScopeFilterGroup | None) -> list[tuple[str, list[str]]] | None:
    if group is None:
        return None
    items: list[tuple[str, list[str]]] = [(flt.column, sorted(flt.values)) for flt in group.filters]
    return sorted(items, key=lambda item: (item[0], tuple(item[1])))


def _compute_rule_recommend_access_fingerprint(
    *,
    auth_policy_revision: int,
    dataset_version: int,
    file_input_version: int | None,
    effective_access: EffectiveDatasetAccess,
    is_person_related: bool,
    is_masked_or_sensitive: bool,
) -> str:
    """计算采样基准的数据集/文件批次版本、行列授权交集与脱敏状态的确定性指纹。"""
    grants_repr = [
        {
            "mode": g.row_scope_mode.value,
            "group": _serialize_row_scope_group(g.row_scope_group),
            "depts": sorted(g.allowed_department_ids) if g.allowed_department_ids is not None else None,
            "fields": {k: v.value for k, v in sorted(g.field_levels.items())},
            "ops": sorted(g.allowed_operations),
            "model": g.model_access_level.value,
        }
        for g in effective_access.effective_grants
    ]
    payload = {
        "auth_policy_revision": int(auth_policy_revision),
        "dataset_version": int(dataset_version),
        "file_input_version": int(file_input_version) if file_input_version is not None else None,
        "uses_legacy_grants": bool(effective_access.uses_legacy_object_grants),
        "row_scope_mode": effective_access.row_scope_mode.value,
        "department_column": effective_access.department_column,
        "allowed_department_ids": (
            sorted(effective_access.allowed_department_ids)
            if effective_access.allowed_department_ids is not None
            else None
        ),
        "denied_department_ids": sorted(effective_access.denied_department_ids),
        "allowed_row_groups": [_serialize_row_scope_group(g) for g in effective_access.allowed_row_groups],
        "denied_row_groups": [_serialize_row_scope_group(g) for g in effective_access.denied_row_groups],
        "field_levels": {k: v.value for k, v in sorted(effective_access.field_levels.items())},
        "partially_hidden_columns": sorted(effective_access.partially_hidden_columns),
        "model_access_level": effective_access.model_access_level.value,
        "grants": grants_repr,
        "is_person_related": bool(is_person_related),
        "is_masked_or_sensitive": bool(is_masked_or_sensitive),
    }
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


async def _load_rule_recommend_dataset_context(
    ctx: TenantContext,
    db: AsyncSession,
    *,
    dataset_id: UUID,
    column: str,
    project_id: UUID | None,
) -> tuple[
    AnalysisDataset,
    dto.DatasetDefinition,
    EffectiveDatasetAccess,
    int | None,
    SourceAccessInput,
    bool,
    bool,
    str,
]:
    """实时校验数据集读/运行权限交集、目标文本列可见性及涉人/脱敏状态，构造 Q16 来源输入与访问指纹。"""
    ds_row = await db.get(AnalysisDataset, dataset_id)
    if ds_row is None:
        raise AppError(ErrorCode.NOT_FOUND, "数据集不存在或无权访问")
    definition = dto.DatasetDefinition.model_validate(ds_row.definition)
    all_cols = all_columns_for_definition(definition)
    read_access = await evaluate_dataset_access(
        db,
        ctx=ctx,
        dataset=ds_row,
        target_project_id=project_id,
        required_operation="read",
        all_columns=all_cols,
    )
    if not read_access.allowed:
        raise AppError(ErrorCode.NOT_FOUND, "数据集不存在或无权访问")
    run_access = await evaluate_dataset_access(
        db,
        ctx=ctx,
        dataset=ds_row,
        target_project_id=project_id,
        required_operation="run",
        all_columns=all_cols,
    )
    if not run_access.allowed:
        raise AppError(ErrorCode.PERMISSION_DENIED, "当前账号缺少该数据集的运行读取权限，无法采样推荐规则")

    if read_access.uses_legacy_object_grants and run_access.uses_legacy_object_grants:
        legacy_obj = await check_object_access(
            db,
            ctx=ctx,
            object_type=DATASET_OBJECT,
            object_id=ds_row.id,
            owner_employee_id=ds_row.owner_employee_id,
            manage_permission=ANALYSIS_DATASET_MANAGE,
        )
        if not legacy_obj.can_read:
            raise AppError(ErrorCode.NOT_FOUND, "数据集不存在或无权访问")
        effective_access = run_access
    else:
        effective_access = intersect_dataset_access(
            read_access,
            run_access,
            satisfied_operations=frozenset({"read", "run"}),
        )
        if not effective_access.allowed:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "当前账号在该数据集上的读取与运行行/列授权交集不可用，无法采样推荐规则",
                detail={"reason": effective_access.denied_reason or "read_run_scope_disjoint"},
            )

    is_person_related = bool(definition.external and definition.external.employee_no_column) or (
        definition.kind == "employees"
    )
    hidden_union = set(effective_access.hidden_columns) | set(effective_access.partially_hidden_columns)
    if not is_person_related and (column not in all_cols or column in hidden_union):
        raise AppError(ErrorCode.VALIDATION_FAILED, "所选字段不存在或当前账号无权读取该列")
    is_masked_or_sensitive = column in effective_access.masked_columns or is_sensitive_key(column)
    effective_policy_model = min_model_access_level(
        read_access.model_access_level,
        min_model_access_level(run_access.model_access_level, effective_access.model_access_level),
    )
    file_input_versions = await dataset_input_versions(db, {ds_row.id})
    file_input_ver = file_input_versions.get(ds_row.id)
    source_input = SourceAccessInput(
        source_id=f"dataset:{ds_row.id}",
        source_kind=definition.kind,
        policy_model_access_level=effective_policy_model,
        has_explicit_policy=not effective_access.uses_legacy_object_grants,
        uses_legacy_object_grants=effective_access.uses_legacy_object_grants,
        person_related=is_person_related,
        protected_summary_available=False,
        has_masked_or_hidden_columns=bool(hidden_union or effective_access.masked_columns),
    )
    fingerprint = _compute_rule_recommend_access_fingerprint(
        auth_policy_revision=int(ctx.grants.policy_version),
        dataset_version=int(ds_row.version),
        file_input_version=file_input_ver,
        effective_access=effective_access,
        is_person_related=is_person_related,
        is_masked_or_sensitive=is_masked_or_sensitive,
    )
    return (
        ds_row,
        definition,
        effective_access,
        file_input_ver,
        source_input,
        is_person_related,
        is_masked_or_sensitive,
        fingerprint,
    )


# 不注册为 AI 工具：规则映射推荐面向前端人工规则配置工作台，候选必须经人工勾选确认后方可保存或发布。
async def recommend_rule_mappings(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    payload: p2.RuleMappingRecommendRequest,
    box: SecretBox,
    settings: Settings,
    clock: UtcClock,
    platform_session_factory: async_sessionmaker[AsyncSession],
    engine_pool: TenantEnginePool | None = None,
    inner_model_builder: InnerModelBuilder | None = None,
) -> p2.RuleMappingRecommendResponse:
    """基于获准脱敏列值样本经核准模型网关推荐业务值映射候选（绝不自动落盘或发布）。"""
    now = read_clock(clock)
    await ensure_tenant_config_loaded(ctx.tenant_id, tenant_session=db, platform_session=platform)
    ctx = await refresh_tenant_grants(ctx, db, platform_session=platform, now=now)
    actor_account_id = ctx.require_human_account_id("AI 规则映射推荐仅供员工使用")
    actor_employee_id = ctx.employee_id
    if actor_employee_id is None:
        raise AppError(ErrorCode.PERMISSION_DENIED, "AI 规则映射推荐仅面向租户员工会话")

    require_permission(ctx, AI_ASSISTANT_USE)
    require_permission(ctx, ANALYSIS_DATASET_READ)
    _require_any_permission(
        ctx,
        (ANALYSIS_DATASET_MANAGE, ANALYSIS_CANVAS_MANAGE),
        "使用 AI 规则映射推荐需要数据集或画布管理权限",
    )

    if payload.project_id is not None:
        proj = await evaluate_project_access(db, ctx=ctx, project_id=payload.project_id)
        if not proj.can_read:
            raise AppError(ErrorCode.NOT_FOUND, "分析项目不存在")
        if not proj.can_edit_assets:
            raise AppError(ErrorCode.PERMISSION_DENIED, "当前项目角色或归档状态不允许使用 AI 规则映射推荐")

    # 仅校验所选规则集权限与类型；严禁将手填规则 target 文案外发给外部模型。
    if payload.rule_set_id is not None:
        rule_set, proj_can_edit = await _load_readable_rule_set(ctx, db, payload.rule_set_id)
        if not _can_edit_rule_set_sync(ctx, rule_set, project_can_edit=proj_can_edit):
            raise AppError(ErrorCode.PERMISSION_DENIED, "当前账号无权编辑目标标准化规则集")
        if rule_set.rule_kind not in {AnalysisRuleKind.VALUE_MAPPING.value, AnalysisRuleKind.COMPOSITE.value}:
            raise AppError(ErrorCode.VALIDATION_FAILED, "仅值映射或复合类型规则集支持 AI 值映射推荐")

    (
        ds_row,
        _definition,
        initial_effective_access,
        initial_file_input_version,
        source_input,
        is_person_related,
        is_masked_or_sensitive,
        initial_access_fingerprint,
    ) = await _load_rule_recommend_dataset_context(
        ctx,
        db,
        dataset_id=payload.dataset_id,
        column=payload.column,
        project_id=payload.project_id,
    )
    initial_dataset_version = int(ds_row.version)
    source_ids = [source_input.source_id]
    run_id = uuid4()

    if is_person_related:
        err = AppError(
            ErrorCode.PERMISSION_DENIED,
            "涉人数据集禁止外发样本，无法使用 AI 推荐标准化映射。",
            detail={"reason": "person_row_slice_forbidden"},
        )
        await _record_rule_recommend_preflight_block(
            db,
            run_id=run_id,
            account_id=actor_account_id,
            employee_id=actor_employee_id,
            source_ids=source_ids,
            error=err,
            now=now,
        )
        raise err

    if is_masked_or_sensitive:
        err = AppError(
            ErrorCode.PERMISSION_DENIED,
            "脱敏列或敏感字段禁止用于 AI 值映射推荐。",
            detail={"reason": "sensitive_or_masked_column_forbidden"},
        )
        await _record_rule_recommend_preflight_block(
            db,
            run_id=run_id,
            account_id=actor_account_id,
            employee_id=actor_employee_id,
            source_ids=source_ids,
            error=err,
            now=now,
        )
        raise err

    # 先校验场景路由、提示词版本与主模型 Q16 样本档授权，未获准即拦截并记录审计（避免未授权探测数据）
    try:
        route = await resolve_scene_route(
            platform,
            db,
            tenant_id=ctx.tenant_id,
            scene=AiScene.ANALYSIS_CHAT,
            app_env=settings.app_env,
            secret_box=box,
            allow_backup_only=True,
        )
        validate_rule_recommend_prompt_version(route.prompt_version)
    except AppError as exc:
        await _record_rule_recommend_preflight_block(
            db,
            run_id=run_id,
            account_id=actor_account_id,
            employee_id=actor_employee_id,
            source_ids=source_ids,
            error=exc,
            now=now,
        )
        raise

    try:
        preflight_decision = ensure_model_target_authorized(
            model_id=route.primary.model_id,
            model_name=route.primary.model_name,
            provider_code=route.primary.provider_code.value,
            is_backup=False,
            tenant_id=ctx.tenant_id,
            sources=(source_input,),
            purpose="sample_inspect",
            requested_level=DatasetModelAccessLevel.SAMPLE,
        )
    except AppError as exc:
        await _record_rule_recommend_preflight_block(
            db,
            run_id=run_id,
            account_id=actor_account_id,
            employee_id=actor_employee_id,
            source_ids=source_ids,
            error=exc,
            now=now,
            model_id=route.primary.model_id,
            model_name=route.primary.model_name,
            provider_code=route.primary.provider_code.value,
        )
        raise

    tenant_allowed_levels = read_tenant_allowed_model_access_levels(ctx.tenant_id)
    allow_summary_counts = (
        DatasetModelAccessLevel.SUMMARY in tenant_allowed_levels
        and source_input.policy_model_access_level
        in {
            DatasetModelAccessLevel.SUMMARY,
            DatasetModelAccessLevel.SAMPLE,
            DatasetModelAccessLevel.DETAIL,
        }
    )

    view, _limits = await _load(
        ctx,
        db,
        payload.dataset_id,
        box,
        settings,
        (ANALYSIS_DATASET_READ,),
        structure_only=False,
        project_id=payload.project_id,
        policy_override=initial_effective_access,
    )
    if view.person_key is not None or view.lookup is not None:
        err = AppError(
            ErrorCode.PERMISSION_DENIED,
            "涉人数据集禁止外发样本，无法使用 AI 推荐标准化映射。",
            detail={"reason": "person_row_slice_forbidden"},
        )
        await _record_rule_recommend_preflight_block(
            db,
            run_id=run_id,
            account_id=actor_account_id,
            employee_id=actor_employee_id,
            source_ids=source_ids,
            error=err,
            now=now,
        )
        raise err

    if payload.column not in view.frame.columns:
        raise AppError(ErrorCode.VALIDATION_FAILED, "所选字段不存在或当前账号无权读取该列")
    col_dtype = view.frame.schema[payload.column]
    if col_dtype != pl.String:
        raise AppError(ErrorCode.VALIDATION_FAILED, "AI 规则映射推荐仅支持文本类字段")

    # 聚合获准行范围内的非空唯一文本值（按频次降序、字典序升序确定性排序）
    non_empty = (
        view.frame.select(pl.col(payload.column).alias("__val__"))
        .filter(pl.col("__val__").is_not_null())
        .with_columns(pl.col("__val__").str.strip_chars().alias("__trimmed__"))
        .filter(pl.col("__trimmed__") != "")
        .group_by("__val__")
        .len(name="__cnt__")
        .sort(["__cnt__", "__val__"], descending=[True, False])
    )
    total_distinct = int(non_empty.height)
    raw_pairs: list[tuple[str, int]] = [
        (str(val), int(cnt)) for val, cnt in non_empty.head(min(payload.max_distinct_values * 2, 120)).iter_rows()
    ]

    # 经过四重纵深消毒与字节预算控制（仅使用批准代号 F1），并丢弃含 PII 脱敏占位符或被改写的项
    sliced = build_sanitized_row_slice(
        rows=[{payload.column: raw_val} for raw_val, _ in raw_pairs],
        col_to_code={payload.column: "F1"},
        visible_columns=[payload.column],
        hidden_columns=(),
        masked_columns=(),
        tier="sample",
        total_rows=total_distinct if allow_summary_counts else None,
        max_rows=len(raw_pairs) if raw_pairs else 1,
        max_bytes=SAMPLE_MAX_BYTES,
        person_related=False,
        has_temp_excel=False,
        include_total_rows=allow_summary_counts,
    )

    samples: list[RuleRecommendValueSample] = []
    code_to_raw: dict[str, str] = {}
    code_to_count: dict[str, int] = {}
    dropped_sensitive = 0
    for (raw_val, freq), sanitized_row in zip(raw_pairs, sliced.rows, strict=False):
        sanitized_val = sanitized_row.get("F1")
        if (
            not isinstance(sanitized_val, str)
            or not sanitized_val.strip()
            or sanitized_val != raw_val
            or len(sanitized_val) > 120
            or _REDACTED_MARKER_RE.search(sanitized_val)
        ):
            dropped_sensitive += 1
            continue
        code = f"V{len(samples) + 1}"
        samples.append(
            RuleRecommendValueSample(
                code=code,
                text=sanitized_val,
                count=freq if allow_summary_counts else None,
            )
        )
        code_to_raw[code] = raw_val
        code_to_count[code] = freq
        if len(samples) >= payload.max_distinct_values:
            break

    truncated = total_distinct > len(samples) or sliced.byte_budget_truncated
    has_sample_counts = any(s.count is not None for s in samples)
    effective_level_enum = preflight_decision.effective_level
    effective_level_str = cast(
        "Any",
        "detail" if effective_level_enum is DatasetModelAccessLevel.DETAIL else "sample",
    )

    if len(samples) < 2:
        await db.rollback()
        return p2.RuleMappingRecommendResponse(
            run_id=run_id,
            dataset_id=payload.dataset_id,
            column=payload.column,
            requires_human_review=True,
            effective_model_access_level=effective_level_enum,
            used_model_name=None,
            used_attempt=None,
            sampled_distinct_count=len(samples),
            truncated=truncated,
            sample_limitation=(
                "当前列经脱敏过滤后有效唯一文本值少于 2 个，无需发起模型映射推荐。"
                if dropped_sensitive == 0
                else (
                    f"当前列经脱敏过滤后有效唯一文本值少于 2 个"
                    f"（已自动跳过 {dropped_sensitive} 项疑似敏感或超长值），无需发起模型推荐。"
                )
            ),
            candidates=[],
        )

    encoded_context = RuleRecommendEncodedContext(
        dataset_code="D1",
        field_code="F1",
        mapping_style=payload.mapping_style,
        effective_level=effective_level_str,
        samples=tuple(samples),
    )

    # 释放当前租户读事务，禁止在外部模型调用期间持有数据库连接或行锁
    await db.rollback()

    def _assert_live_context_matches_baseline(
        *,
        live_ds: AnalysisDataset,
        live_effective_access: EffectiveDatasetAccess,
        live_file_input_version: int | None,
        live_person: bool,
        live_masked: bool,
        live_fingerprint: str,
    ) -> None:
        if live_person or live_masked:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "数据集涉人或列脱敏策略已变更，已拦截本次模型外发与结果返回",
                detail={"reason": "dataset_policy_tightened"},
            )
        if not initial_effective_access.uses_legacy_object_grants and not access_covers_baseline(
            live_effective_access, initial_effective_access
        ):
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "数据集行/列授权范围已收紧或变更，已拦截本次外发与结果返回",
                detail={"reason": "dataset_scope_narrowed"},
            )
        if int(live_ds.version) != initial_dataset_version or live_file_input_version != initial_file_input_version:
            raise AppError(
                ErrorCode.OBJECT_VERSION_CONFLICT,
                "目标数据集或文件输入批次版本在推荐期间已变更，请重新发起推荐",
                detail={"reason": "dataset_version_changed"},
            )
        if live_fingerprint != initial_access_fingerprint:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "数据集授权行域、列策略或模型访问级别已变化，请重新发起推荐",
                detail={"reason": "dataset_policy_changed"},
            )

    async def _recheck() -> None:
        live_now = read_clock(clock)
        async with (
            platform_session_factory() as ps,
            open_tenant_session(
                ctx.tenant_id,
                platform_session=ps,
                engine_pool=engine_pool,
                now=live_now,
            ) as ts,
        ):
            await verify_live_tenant_session(ctx, ps, now=live_now)
            await ensure_tenant_config_loaded(ctx.tenant_id, tenant_session=ts, platform_session=ps)
            current = await refresh_tenant_grants(ctx, ts, platform_session=ps, now=live_now)
            require_permission(current, AI_ASSISTANT_USE)
            require_permission(current, ANALYSIS_DATASET_READ)
            _require_any_permission(
                current,
                (ANALYSIS_DATASET_MANAGE, ANALYSIS_CANVAS_MANAGE),
                "使用 AI 规则映射推荐需要数据集或画布管理权限",
            )
            if payload.project_id is not None:
                live_proj = await evaluate_project_access(ts, ctx=current, project_id=payload.project_id)
                if not live_proj.can_read or not live_proj.can_edit_assets:
                    raise AppError(ErrorCode.PERMISSION_DENIED, "项目权限已变更，已停止本次规则映射推荐")
            if payload.rule_set_id is not None:
                live_rs, live_proj_edit = await _load_readable_rule_set(current, ts, payload.rule_set_id)
                if not _can_edit_rule_set_sync(current, live_rs, project_can_edit=live_proj_edit):
                    raise AppError(ErrorCode.PERMISSION_DENIED, "规则集编辑权限已变更，已停止本次规则映射推荐")
            (
                live_ds,
                _,
                live_effective_access,
                live_file_input_version,
                _,
                live_person,
                live_masked,
                live_fingerprint,
            ) = await _load_rule_recommend_dataset_context(
                current,
                ts,
                dataset_id=payload.dataset_id,
                column=payload.column,
                project_id=payload.project_id,
            )
            _assert_live_context_matches_baseline(
                live_ds=live_ds,
                live_effective_access=live_effective_access,
                live_file_input_version=live_file_input_version,
                live_person=live_person,
                live_masked=live_masked,
                live_fingerprint=live_fingerprint,
            )

    async def _authorize_target(
        model_id: UUID,
        model_name: str,
        provider_code: str,
        is_backup: bool,
    ) -> tuple[str, UUID]:
        live_now = read_clock(clock)
        async with (
            platform_session_factory() as ps,
            open_tenant_session(
                ctx.tenant_id,
                platform_session=ps,
                engine_pool=engine_pool,
                now=live_now,
            ) as ts,
        ):
            await verify_live_tenant_session(ctx, ps, now=live_now)
            target_row = (
                await ps.execute(
                    sa.select(AiModel, AiProvider)
                    .join(AiProvider, AiProvider.provider_code == AiModel.provider_code)
                    .where(AiModel.id == model_id)
                    .execution_options(populate_existing=True)
                )
            ).one_or_none()
            if (
                target_row is None
                or not target_row[0].enabled
                or not target_row[1].enabled
                or target_row[0].model_name != model_name
                or target_row[0].provider_code.value != provider_code
            ):
                raise AppError(
                    ErrorCode.PERMISSION_DENIED,
                    "目标分析模型或供应商已停用或身份已变更，已停止本次发送",
                    detail={
                        "reason": "fallback_model_not_authorized" if is_backup else "model_access_denied",
                        "denied_reason": "model_disabled",
                        "model_id": str(model_id),
                    },
                )
            await ensure_tenant_config_loaded(ctx.tenant_id, tenant_session=ts, platform_session=ps)
            current = await refresh_tenant_grants(ctx, ts, platform_session=ps, now=live_now)
            (
                live_ds,
                _,
                live_effective_access,
                live_file_input_version,
                live_source_input,
                live_person,
                live_masked,
                live_fingerprint,
            ) = await _load_rule_recommend_dataset_context(
                current,
                ts,
                dataset_id=payload.dataset_id,
                column=payload.column,
                project_id=payload.project_id,
            )
            _assert_live_context_matches_baseline(
                live_ds=live_ds,
                live_effective_access=live_effective_access,
                live_file_input_version=live_file_input_version,
                live_person=live_person,
                live_masked=live_masked,
                live_fingerprint=live_fingerprint,
            )
        if has_sample_counts:
            ensure_model_target_authorized(
                model_id=model_id,
                model_name=model_name,
                provider_code=provider_code,
                is_backup=is_backup,
                tenant_id=ctx.tenant_id,
                sources=(live_source_input,),
                purpose="summary_qa",
                requested_level=DatasetModelAccessLevel.SUMMARY,
            )
        decision = ensure_model_target_authorized(
            model_id=model_id,
            model_name=model_name,
            provider_code=provider_code,
            is_backup=is_backup,
            tenant_id=ctx.tenant_id,
            sources=(live_source_input,),
            purpose="sample_inspect",
            requested_level=DatasetModelAccessLevel.SAMPLE,
        )
        assert decision.used_model_id is not None
        return decision.effective_level.value, decision.used_model_id

    turn = RuleRecommendTurn(
        context=encoded_context,
        check=_recheck,
        authorize_target=_authorize_target,
        retry_limit=1,
    )
    gateway_model = GatewayModel(
        route=route,
        platform_session_factory=platform_session_factory,
        tenant_id=ctx.tenant_id,
        account_id=actor_account_id,
        employee_id=actor_employee_id,
        run_id=run_id,
        conversation_id=None,
        canvas_id=None,
        project_id=payload.project_id,
        task_id=None,
        access_scope="rule_recommend",
        source_ids=source_ids,
        engine_pool=engine_pool,
        clock=lambda: read_clock(clock),
        inner_model_builder=inner_model_builder,
    )
    gateway_model.analysis = turn
    recommend_result = await run_rule_recommend(gateway_model, turn=turn)

    # 等待模型响应返回后、还原真实列值与样本频次给前端前，再做一次实时权限、行域、版本与模型身份复核
    await _recheck()
    if recommend_result.model_id is not None:
        await _authorize_target(
            recommend_result.model_id,
            recommend_result.model_name or "",
            recommend_result.provider_code or "",
            recommend_result.attempt == "fallback",
        )

    candidates: list[p2.RuleMappingCandidate] = []
    seen_pairs: set[tuple[tuple[str, ...], str, bool]] = set()
    for raw_cand in recommend_result.output.candidates:
        resolved_codes: list[str] = []
        resolved_sources: list[str] = []
        seen_src: set[str] = set()
        for code in raw_cand.source_codes:
            raw_val = code_to_raw.get(code)
            if raw_val is None or raw_val in seen_src:
                continue
            seen_src.add(raw_val)
            resolved_codes.append(code)
            resolved_sources.append(raw_val)
        if not resolved_sources:
            continue
        target_val = raw_cand.target.strip()
        if (
            not target_val
            or len(target_val) > 256
            or _REDACTED_MARKER_RE.search(target_val)
            or redact_text(target_val) != target_val
        ):
            continue
        # 过滤仅含单一值且与目标值等价的无效恒等映射
        if len(resolved_sources) == 1:
            same = (
                resolved_sources[0] == target_val
                if raw_cand.case_sensitive
                else resolved_sources[0].lower() == target_val.lower()
            )
            if same:
                continue
        dedup_key = (tuple(resolved_sources), target_val, bool(raw_cand.case_sensitive))
        if dedup_key in seen_pairs:
            continue
        seen_pairs.add(dedup_key)
        candidates.append(
            p2.RuleMappingCandidate(
                candidate_id=f"cand_{len(candidates) + 1}",
                sources=resolved_sources,
                target=target_val,
                case_sensitive=bool(raw_cand.case_sensitive),
                confidence=raw_cand.confidence,
                rationale=raw_cand.rationale.strip(),
                sample_count=sum(code_to_count[c] for c in resolved_codes),
            )
        )

    final_level = (
        DatasetModelAccessLevel(turn.effective_model_access_level)
        if turn.effective_model_access_level
        else effective_level_enum
    )
    limitation_parts = [
        f"仅基于获准脱敏唯一列值样本（{len(samples)} 项"
        + (f" / 全部 {total_distinct} 项" if allow_summary_counts else "，未外发频次与全量汇总")
        + "）生成候选映射；"
    ]
    if truncated:
        limitation_parts.append("已触发采样数量或字节预算截断；")
    if dropped_sensitive > 0:
        limitation_parts.append(f"已自动剔除 {dropped_sensitive} 项疑似敏感或超长值；")
    limitation_parts.append("所有推荐结果仅供人工核对勾选，确认保存或发布前不会自动生效。")

    return p2.RuleMappingRecommendResponse(
        run_id=run_id,
        dataset_id=payload.dataset_id,
        column=payload.column,
        requires_human_review=True,
        effective_model_access_level=final_level,
        used_model_name=turn.used_model_name,
        used_attempt=turn.used_attempt,
        sampled_distinct_count=len(samples),
        truncated=truncated,
        sample_limitation="".join(limitation_parts),
        candidates=candidates,
    )


__all__ = [
    "create_rule_set",
    "delete_rule_set",
    "diff_rule_versions",
    "explain_rule_impact",
    "get_rule_set",
    "list_rule_sets",
    "publish_rule_version",
    "recommend_rule_mappings",
]
