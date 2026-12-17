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
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import TenantAuditAction, TenantContext, write_tenant_audit
from app.auth.analysis_access import (
    evaluate_dataset_access,
    evaluate_project_access,
    list_accessible_project_ids,
)
from app.auth.authorization import align_read_grants_to_snapshot
from app.auth.guard import UtcClock, enter_tenant_write_guard, read_clock
from app.auth.permissions import (
    ANALYSIS_CANVAS_MANAGE,
    ANALYSIS_CANVAS_READ,
    ANALYSIS_DATASET_MANAGE,
    ANALYSIS_DATASET_READ,
)
from app.auth.tenant_audit import TenantAuditActorType, TenantAuditOutcome
from app.core.errors import AppError, ErrorCode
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
)
from app.modules.analysis import phase2_assets_schemas as p2
from app.modules.analysis.validation import canvas_access, has_permission
from app.modules.analysis.versions_service import (
    check_dependencies_authorized,
    extract_dataset_ids_from_definition,
    extract_rule_versions_from_definition,
    merge_rule_versions_maps,
    parse_rule_versions_map,
)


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
        if not c_access.can_read:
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

    affected_reports: list[p2.RuleImpactAssetRef] = []
    for report in report_rows:
        if not _proj_visible(report.project_id):
            continue
        if (
            report.project_id is None
            and report.owner_employee_id != ctx.employee_id
            and not has_permission(ctx, ANALYSIS_CANVAS_MANAGE)
        ):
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


__all__ = [
    "create_rule_set",
    "delete_rule_set",
    "diff_rule_versions",
    "explain_rule_impact",
    "get_rule_set",
    "list_rule_sets",
    "publish_rule_version",
]
