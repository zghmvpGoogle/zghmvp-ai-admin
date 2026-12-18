"""画布不可变历史版本快照、结构化差异对比与安全回滚服务（P2-03 / #338，Q24）。

不注册为 AI 工具：画布历史版本回滚会修改正式画布定义、同步数据集依赖并清空过期 Python 确认签章，仅由受控人工接口触发。
"""

from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Literal
from uuid import UUID, uuid4

import sqlalchemy as sa
from pydantic import JsonValue, TypeAdapter
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import TenantAuditAction, TenantContext, write_tenant_audit
from app.auth.analysis_access import evaluate_dataset_access, evaluate_project_access
from app.auth.authorization import align_read_grants_to_snapshot
from app.auth.guard import UtcClock, enter_tenant_write_guard, read_clock, utc_now
from app.auth.permissions import (
    ANALYSIS_CANVAS_MANAGE,
    ANALYSIS_CANVAS_READ,
    ANALYSIS_DATASET_READ,
    ANALYSIS_PYTHON_AUTHOR,
)
from app.auth.tenant_audit import TenantAuditActorType, TenantAuditOutcome
from app.core.errors import AppError, ErrorCode
from app.db.tenant.analysis import (
    AnalysisCanvas,
    AnalysisCanvasVersion,
    AnalysisDataset,
    AnalysisRuleSet,
    CanvasDataset,
)
from app.engine.analytics.plan import digest
from app.modules.analysis import phase2_assets_schemas as p2
from app.modules.analysis import schemas as dto
from app.modules.analysis.validation import (
    authorized_dependencies,
    canvas_access,
    has_permission,
    require_permission,
)

_JSON_VALUE_ADAPTER = TypeAdapter[JsonValue](JsonValue)


def _to_json_value(raw: object) -> JsonValue:
    return _JSON_VALUE_ADAPTER.validate_python(json.loads(json.dumps(raw, ensure_ascii=False, default=str)))


_MAX_SUBFLOW_TRAVERSAL_DEPTH = 16


def _validate_rule_set_uuid(raw_id: object, *, field_name: str, error_code: ErrorCode) -> str:
    if not isinstance(raw_id, str) or not raw_id.strip():
        raise AppError(
            error_code,
            f"{field_name} 包含非法的规则集标识",
            detail={"reason": "invalid_rule_set_id", "field": field_name},
        )
    try:
        return str(UUID(raw_id.strip()))
    except ValueError as exc:
        raise AppError(
            error_code,
            f"{field_name} 包含无效的 UUID 规则集标识",
            detail={"reason": "invalid_rule_set_id", "field": field_name},
        ) from exc


def parse_rule_versions_map(
    raw: object,
    *,
    field_name: str = "rule_versions",
    error_code: ErrorCode = ErrorCode.INTERNAL_ERROR,
) -> dict[str, list[int]]:
    """严格解析 `rule_set_id -> list[int]` 新契约，拒绝旧标量形态与损坏数据（Fail-Fast）。"""
    if not isinstance(raw, Mapping):
        raise AppError(
            error_code,
            f"{field_name} 格式损坏：必须为规则版本映射对象",
            detail={"reason": "invalid_rule_versions_format", "field": field_name},
        )
    out: dict[str, list[int]] = {}
    for raw_key, raw_val in raw.items():
        key = _validate_rule_set_uuid(raw_key, field_name=field_name, error_code=error_code)
        if not isinstance(raw_val, list) or len(raw_val) == 0:
            raise AppError(
                error_code,
                f"{field_name}[{key}] 格式损坏：必须为非空正整数版本列表",
                detail={"reason": "invalid_rule_versions_format", "field": field_name, "rule_set_id": key},
            )
        vers: set[int] = set()
        for item in raw_val:
            if not isinstance(item, int) or isinstance(item, bool) or item < 1:
                raise AppError(
                    error_code,
                    f"{field_name}[{key}] 包含非法规则版本号",
                    detail={"reason": "invalid_rule_versions_format", "field": field_name, "rule_set_id": key},
                )
            vers.add(int(item))
        out[key] = sorted(vers)
    return dict(sorted(out.items()))


def merge_rule_versions_maps(
    *maps: Mapping[str, list[int]] | None,
    field_name: str = "rule_versions",
    error_code: ErrorCode = ErrorCode.INTERNAL_ERROR,
) -> dict[str, list[int]]:
    """严格合并多份新契约规则版本映射，保留每个规则集被引用的全部去重排序版本号。"""
    buckets: dict[str, set[int]] = {}
    for mapping in maps:
        if mapping is None:
            continue
        parsed = parse_rule_versions_map(mapping, field_name=field_name, error_code=error_code)
        for key, vers in parsed.items():
            buckets.setdefault(key, set()).update(vers)
    return {key: sorted(vers) for key, vers in sorted(buckets.items()) if vers}


def _collect_rule_versions_from_nodes(
    nodes: Sequence[Any],
    buckets: dict[str, set[int]],
    *,
    depth: int = 0,
) -> None:
    if depth > _MAX_SUBFLOW_TRAVERSAL_DEPTH:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            f"子流程嵌套层级超过上限（最多 {_MAX_SUBFLOW_TRAVERSAL_DEPTH} 层）",
            detail={"reason": "subflow_max_depth_exceeded", "max_depth": _MAX_SUBFLOW_TRAVERSAL_DEPTH},
        )
    for node in nodes:
        if not isinstance(node, Mapping):
            continue
        node_type = node.get("type")
        cfg = node.get("config")
        if not isinstance(cfg, Mapping):
            continue
        if node_type == "standardize":
            raw_id = cfg.get("rule_set_id")
            if raw_id is None:
                continue
            normalized_id = _validate_rule_set_uuid(
                raw_id,
                field_name="standardize.rule_set_id",
                error_code=ErrorCode.VALIDATION_FAILED,
            )
            raw_ver = cfg.get("rule_version")
            if raw_ver is None:
                continue
            if isinstance(raw_ver, bool) or not isinstance(raw_ver, int) or raw_ver < 1:
                raise AppError(
                    ErrorCode.VALIDATION_FAILED,
                    "标准化节点包含非法规则版本号",
                    detail={"reason": "invalid_rule_version", "rule_set_id": normalized_id},
                )
            buckets.setdefault(normalized_id, set()).add(int(raw_ver))
        elif node_type == "subflow":
            steps = cfg.get("steps")
            if isinstance(steps, Sequence) and not isinstance(steps, (str, bytes)):
                _collect_rule_versions_from_nodes(steps, buckets, depth=depth + 1)
            sub_def = cfg.get("definition")
            if isinstance(sub_def, Mapping):
                sub_nodes = sub_def.get("nodes")
                if isinstance(sub_nodes, Sequence) and not isinstance(sub_nodes, (str, bytes)):
                    _collect_rule_versions_from_nodes(sub_nodes, buckets, depth=depth + 1)


def extract_rule_versions_from_definition(definition: Mapping[str, Any]) -> dict[str, list[int]]:
    """递归提取画布或子流程（含嵌套子流程步骤）中全部 standardize 节点引用的 `rule_set_id -> sorted list[int]`。"""
    nodes = definition.get("nodes")
    if not isinstance(nodes, list):
        return {}
    buckets: dict[str, set[int]] = {}
    _collect_rule_versions_from_nodes(nodes, buckets)
    return {key: sorted(vers) for key, vers in sorted(buckets.items()) if vers}


def extract_dataset_ids_from_definition(definition: Mapping[str, Any]) -> set[UUID]:
    """从画布定义中提取全部 dataset 节点引用的数据集 UUID 集合。"""
    nodes = definition.get("nodes")
    if not isinstance(nodes, list):
        return set()
    ids: set[UUID] = set()
    for node in nodes:
        if not isinstance(node, Mapping) or node.get("type") != "dataset":
            continue
        cfg = node.get("config")
        if not isinstance(cfg, Mapping):
            continue
        raw_id = cfg.get("dataset_id")
        if raw_id is None:
            continue
        try:
            ids.add(UUID(str(raw_id)))
        except ValueError:
            continue
    return ids


def _has_python_nodes(definition: Mapping[str, Any]) -> bool:
    nodes = definition.get("nodes")
    if not isinstance(nodes, list):
        return False
    return any(isinstance(node, Mapping) and node.get("type") == "python" for node in nodes)


def compute_canonical_plan_sha256(
    definition: Mapping[str, Any],
    parameters: Sequence[Mapping[str, Any]] | None = None,
) -> str:
    """计算规范化画布计划 SHA-256（忽略画布 UI 坐标，对节点/连线/参数按稳定键排序以确保跨版本确定性比对）。"""
    raw_nodes = definition.get("nodes")
    nodes = (
        sorted(
            (dict(n) for n in raw_nodes if isinstance(n, Mapping)),
            key=lambda item: str(item.get("id", "")),
        )
        if isinstance(raw_nodes, list)
        else []
    )
    raw_edges = definition.get("edges")
    edges = (
        sorted(
            (dict(e) for e in raw_edges if isinstance(e, Mapping)),
            key=lambda item: str(item.get("id", "")),
        )
        if isinstance(raw_edges, list)
        else []
    )
    params = sorted(
        (dict(p) for p in (parameters or ()) if isinstance(p, Mapping)),
        key=lambda item: str(item.get("name", "")),
    )
    canonical = {
        "schema_version": definition.get("schema_version", 2),
        "nodes": nodes,
        "edges": edges,
        "parameters": params,
    }
    encoded = json.dumps(canonical, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


async def check_dependencies_authorized(
    ctx: TenantContext,
    db: AsyncSession,
    ids: set[UUID],
    *,
    project_id: UUID | None,
    lock: bool = False,
    required_operation: str = "read",
) -> bool:
    """核验一组依赖数据集（同时兼容普通数据集与派生数据集）当前均对调用者授权。"""
    if not ids:
        return True
    if not has_permission(ctx, ANALYSIS_DATASET_READ):
        return False
    stmt = sa.select(AnalysisDataset).where(AnalysisDataset.id.in_(ids)).order_by(AnalysisDataset.id.asc())
    if lock:
        stmt = stmt.with_for_update(read=True)
    rows = (await db.scalars(stmt)).all()
    if len(rows) != len(ids):
        return False

    regular_ids: set[UUID] = set()
    derived_rows: list[AnalysisDataset] = []
    for row in rows:
        if isinstance(row.definition, Mapping) and row.definition.get("kind") == "derived":
            derived_rows.append(row)
        else:
            regular_ids.add(row.id)

    if regular_ids and (
        await authorized_dependencies(
            ctx,
            db,
            regular_ids,
            lock=False,
            project_id=project_id,
            required_operation=required_operation,
        )
        is None
    ):
        return False

    for d_row in derived_rows:
        if d_row.project_id is not None:
            d_proj = await evaluate_project_access(db, ctx=ctx, project_id=d_row.project_id)
            if not d_proj.can_read:
                return False
        raw_derived = d_row.definition.get("derived") if isinstance(d_row.definition, Mapping) else None
        raw_cols = raw_derived.get("columns") if isinstance(raw_derived, Mapping) else None
        all_cols = list(raw_cols) if isinstance(raw_cols, Mapping) else []
        access = await evaluate_dataset_access(
            db,
            ctx=ctx,
            dataset=d_row,
            target_project_id=project_id,
            required_operation=required_operation,
            all_columns=all_cols,
        )
        if not access.allowed or access.uses_legacy_object_grants:
            return False
    return True


def parse_version_int_map(
    raw: object,
    *,
    field_name: str,
    error_code: ErrorCode = ErrorCode.INTERNAL_ERROR,
) -> dict[str, int] | None:
    """严格解析 `dataset_id -> int` 版本映射；None 表示历史未记录（未知），损坏格式 Fail-Fast。"""
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise AppError(
            error_code,
            f"{field_name} 格式损坏：必须为数据集版本映射对象",
            detail={"reason": "invalid_dataset_versions_format", "field": field_name},
        )
    out: dict[str, int] = {}
    for raw_key, raw_val in raw.items():
        if not isinstance(raw_key, str) or not raw_key.strip():
            raise AppError(
                error_code,
                f"{field_name} 包含非法的数据集标识",
                detail={"reason": "invalid_dataset_versions_format", "field": field_name},
            )
        try:
            key = str(UUID(raw_key.strip()))
        except ValueError as exc:
            raise AppError(
                error_code,
                f"{field_name} 包含无效的 UUID 数据集标识",
                detail={"reason": "invalid_dataset_versions_format", "field": field_name},
            ) from exc
        if isinstance(raw_val, bool) or not isinstance(raw_val, int) or raw_val < 1:
            raise AppError(
                error_code,
                f"{field_name}[{key}] 包含非法数据集版本号",
                detail={"reason": "invalid_dataset_versions_format", "field": field_name, "dataset_id": key},
            )
        out[key] = int(raw_val)
    return dict(sorted(out.items()))


async def _capture_live_data_version_maps(
    db: AsyncSession,
    dataset_ids: set[UUID],
) -> tuple[dict[str, int], dict[str, int]]:
    """在同一事务内读取指定数据集当前版本号与持久化文件数据集输入批次版本号。"""
    if not dataset_ids:
        return {}, {}
    rows = (await db.scalars(sa.select(AnalysisDataset).where(AnalysisDataset.id.in_(dataset_ids)))).all()
    ds_versions: dict[str, int] = {}
    file_versions: dict[str, int] = {}
    for row in rows:
        key = str(row.id)
        ds_versions[key] = int(row.version)
        definition = dto.DatasetDefinition.model_validate(row.definition)
        if definition.file is not None:
            file_versions[key] = int(definition.file.input_version)
    return dict(sorted(ds_versions.items())), dict(sorted(file_versions.items()))


async def _collect_visible_live_dataset_meta(
    ctx: TenantContext,
    db: AsyncSession,
    dataset_ids: set[UUID],
    *,
    project_id: UUID | None,
) -> tuple[dict[str, int], dict[str, int], dict[str, str]]:
    """仅返回当前账号有权读取的数据集当前版本、文件批次版本与名称（严禁泄露无权数据集名）。"""
    if not dataset_ids or not has_permission(ctx, ANALYSIS_DATASET_READ):
        return {}, {}, {}
    rows = (await db.scalars(sa.select(AnalysisDataset).where(AnalysisDataset.id.in_(dataset_ids)))).all()
    live_ds: dict[str, int] = {}
    live_file: dict[str, int] = {}
    names: dict[str, str] = {}
    for row in rows:
        ds_def = dto.DatasetDefinition.model_validate(row.definition)
        raw_cols: list[str] = []
        if ds_def.external is not None:
            raw_cols = list(ds_def.external.columns)
        elif ds_def.file is not None:
            raw_cols = list(ds_def.file.columns)
        elif ds_def.derived is not None:
            raw_cols = list(ds_def.derived.columns)
        access = await evaluate_dataset_access(
            db,
            ctx=ctx,
            dataset=row,
            target_project_id=project_id,
            required_operation="read",
            all_columns=raw_cols,
        )
        if not access.allowed:
            continue
        key = str(row.id)
        live_ds[key] = int(row.version)
        names[key] = row.name
        if ds_def.file is not None:
            live_file[key] = int(ds_def.file.input_version)
    return dict(sorted(live_ds.items())), dict(sorted(live_file.items())), dict(sorted(names.items()))


async def record_canvas_version_snapshot(
    db: AsyncSession,
    *,
    canvas: AnalysisCanvas,
    actor_employee_id: UUID,
    note: str | None = None,
    restored_from_version: int | None = None,
    created_at: datetime | None = None,
    record_data_versions: bool = True,
) -> AnalysisCanvasVersion:
    """在同一写事务内写入不可变画布历史版本快照并 flush（绝不自行 commit）。"""
    ds_uuid_ids = extract_dataset_ids_from_definition(canvas.definition)
    ds_ids = sorted(str(did) for did in ds_uuid_ids)
    rule_versions = extract_rule_versions_from_definition(canvas.definition)
    if record_data_versions:
        ds_versions, file_input_versions = await _capture_live_data_version_maps(db, ds_uuid_ids)
    else:
        ds_versions, file_input_versions = None, None
    plan_sha256 = compute_canonical_plan_sha256(canvas.definition, canvas.parameters)
    clean_note = note.strip()[:255] or None if isinstance(note, str) else None
    resolved_created_at = created_at
    if resolved_created_at is None:
        insp = sa.inspect(canvas)
        raw_updated = None if "updated_at" in insp.unloaded else canvas.updated_at
        resolved_created_at = raw_updated or utc_now()
    snapshot = AnalysisCanvasVersion(
        id=uuid4(),
        canvas_id=canvas.id,
        version=canvas.version,
        name=canvas.name,
        note=clean_note,
        definition=copy.deepcopy(canvas.definition),
        parameters=copy.deepcopy(canvas.parameters),
        is_recipe=canvas.is_recipe,
        dataset_ids=ds_ids,
        rule_versions=rule_versions,
        dataset_versions=ds_versions,
        file_input_versions=file_input_versions,
        plan_sha256=plan_sha256,
        restored_from_version=restored_from_version,
        created_by=actor_employee_id,
        created_at=resolved_created_at,
    )
    db.add(snapshot)
    await db.flush()
    return snapshot


async def _load_readable_canvas(
    ctx: TenantContext,
    db: AsyncSession,
    canvas_id: UUID,
) -> AnalysisCanvas:
    if ctx.is_support_session or ctx.is_service_account:
        raise AppError(ErrorCode.PERMISSION_DENIED, "画布历史版本仅供本租户员工查看")
    require_permission(ctx, ANALYSIS_CANVAS_READ)
    ctx.require_human_account_id("画布历史版本仅供员工查看")
    canvas = await db.get(AnalysisCanvas, canvas_id)
    if canvas is None:
        raise AppError(ErrorCode.NOT_FOUND, "画布不可用")
    access = await canvas_access(ctx, db, canvas)
    if not access.can_view:
        raise AppError(ErrorCode.NOT_FOUND, "画布不可用")
    if canvas.project_id is not None and not access.via_internal_share:
        proj = await evaluate_project_access(db, ctx=ctx, project_id=canvas.project_id)
        if not proj.can_read:
            raise AppError(ErrorCode.NOT_FOUND, "画布不可用")
    dep_ids = extract_dataset_ids_from_definition(canvas.definition) | canvas.dataset_ids
    if not await check_dependencies_authorized(ctx, db, dep_ids, project_id=canvas.project_id):
        raise AppError(ErrorCode.NOT_FOUND, "画布不可用")
    return canvas


def _snapshot_to_item(row: AnalysisCanvasVersion, *, current_version: int) -> p2.CanvasVersionItem:
    ds_vers = parse_version_int_map(row.dataset_versions, field_name="canvas_version.dataset_versions")
    file_vers = parse_version_int_map(row.file_input_versions, field_name="canvas_version.file_input_versions")
    recorded = ds_vers is not None and file_vers is not None
    return p2.CanvasVersionItem(
        id=row.id,
        canvas_id=row.canvas_id,
        version=row.version,
        name=row.name,
        note=row.note,
        is_recipe=row.is_recipe,
        dataset_ids=[UUID(str(d)) for d in (row.dataset_ids or [])],
        rule_versions=parse_rule_versions_map(row.rule_versions, field_name="canvas_version.rule_versions"),
        dataset_versions=ds_vers,
        file_input_versions=file_vers,
        data_versions_recorded=recorded,
        plan_sha256=row.plan_sha256,
        restored_from_version=row.restored_from_version,
        created_by=row.created_by,
        created_at=row.created_at,
        is_current=row.version == current_version,
    )


def _fallback_current_item(canvas: AnalysisCanvas) -> p2.CanvasVersionItem:
    # 无历史快照行时严禁以当前在线数据集版本伪造历史快照记录，显式标记为未记录（未知）。
    return p2.CanvasVersionItem(
        id=None,
        canvas_id=canvas.id,
        version=canvas.version,
        name=canvas.name,
        note=None,
        is_recipe=canvas.is_recipe,
        dataset_ids=sorted(extract_dataset_ids_from_definition(canvas.definition) | canvas.dataset_ids),
        rule_versions=extract_rule_versions_from_definition(canvas.definition),
        dataset_versions=None,
        file_input_versions=None,
        data_versions_recorded=False,
        plan_sha256=compute_canonical_plan_sha256(canvas.definition, canvas.parameters),
        restored_from_version=None,
        created_by=canvas.created_by,
        created_at=canvas.updated_at,
        is_current=True,
    )


async def list_canvas_versions(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    canvas_id: UUID,
) -> p2.CanvasVersionList:
    """查询指定画布的历史版本列表（按 version DESC 排列；老画布尚无历史快照时回退返回当前版本摘要）。"""
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
    canvas = await _load_readable_canvas(ctx, db, canvas_id)

    rows = (
        await db.scalars(
            sa.select(AnalysisCanvasVersion)
            .where(AnalysisCanvasVersion.canvas_id == canvas_id)
            .order_by(AnalysisCanvasVersion.version.desc())
        )
    ).all()

    items = [_snapshot_to_item(row, current_version=canvas.version) for row in rows]
    if not any(item.version == canvas.version for item in items):
        items.insert(0, _fallback_current_item(canvas))
        items.sort(key=lambda item: item.version, reverse=True)

    all_referenced_ds: set[UUID] = set(canvas.dataset_ids) | extract_dataset_ids_from_definition(canvas.definition)
    for item in items:
        all_referenced_ds.update(item.dataset_ids)
        if item.dataset_versions:
            all_referenced_ds.update(UUID(k) for k in item.dataset_versions)
        if item.file_input_versions:
            all_referenced_ds.update(UUID(k) for k in item.file_input_versions)
    live_ds_vers, live_file_vers, ds_names = await _collect_visible_live_dataset_meta(
        ctx, db, all_referenced_ds, project_id=canvas.project_id
    )
    return p2.CanvasVersionList(
        canvas_id=canvas.id,
        current_version=canvas.version,
        items=items,
        live_dataset_versions=live_ds_vers,
        live_file_input_versions=live_file_vers,
        dataset_names=ds_names,
    )


def _load_version_payload(
    canvas: AnalysisCanvas,
    row: AnalysisCanvasVersion | None,
    requested_version: int,
) -> tuple[
    str,
    bool,
    Mapping[str, Any],
    Sequence[Mapping[str, Any]],
    dict[str, list[int]],
    dict[str, int] | None,
    dict[str, int] | None,
    str,
]:
    if row is not None:
        return (
            row.name,
            row.is_recipe,
            row.definition,
            row.parameters,
            parse_rule_versions_map(row.rule_versions, field_name="canvas_version.rule_versions"),
            parse_version_int_map(row.dataset_versions, field_name="canvas_version.dataset_versions"),
            parse_version_int_map(row.file_input_versions, field_name="canvas_version.file_input_versions"),
            row.plan_sha256,
        )
    if requested_version == canvas.version:
        return (
            canvas.name,
            canvas.is_recipe,
            canvas.definition,
            canvas.parameters,
            extract_rule_versions_from_definition(canvas.definition),
            None,
            None,
            compute_canonical_plan_sha256(canvas.definition, canvas.parameters),
        )
    raise AppError(ErrorCode.NOT_FOUND, f"画布历史版本 v{requested_version} 不存在")


def _diff_node_fields(before: Mapping[str, Any], after: Mapping[str, Any]) -> list[p2.CanvasNodeFieldChange]:
    changes: list[p2.CanvasNodeFieldChange] = [
        p2.CanvasNodeFieldChange(
            field=meta_key,
            before=_to_json_value(before.get(meta_key)),
            after=_to_json_value(after.get(meta_key)),
        )
        for meta_key in ("type", "label", "config_version")
        if before.get(meta_key) != after.get(meta_key)
    ]
    b_cfg_raw = before.get("config")
    a_cfg_raw = after.get("config")
    b_cfg: Mapping[str, Any] = b_cfg_raw if isinstance(b_cfg_raw, Mapping) else {}
    a_cfg: Mapping[str, Any] = a_cfg_raw if isinstance(a_cfg_raw, Mapping) else {}
    changes.extend(
        p2.CanvasNodeFieldChange(
            field=f"config.{cfg_key}",
            before=_to_json_value(b_cfg.get(cfg_key)),
            after=_to_json_value(a_cfg.get(cfg_key)),
        )
        for cfg_key in sorted(set(b_cfg) | set(a_cfg))
        if b_cfg.get(cfg_key) != a_cfg.get(cfg_key)
    )
    return changes


async def diff_canvas_versions(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    canvas_id: UUID,
    from_version: int,
    to_version: int,
) -> p2.CanvasVersionDiff:
    """对比同一画布两个历史版本间的节点、连线、参数、规则版本及计划哈希差异。"""
    if from_version < 1 or to_version < 1:
        raise AppError(ErrorCode.VALIDATION_FAILED, "版本号必须为正整数")
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
    canvas = await _load_readable_canvas(ctx, db, canvas_id)

    rows = (
        await db.scalars(
            sa.select(AnalysisCanvasVersion).where(
                AnalysisCanvasVersion.canvas_id == canvas_id,
                AnalysisCanvasVersion.version.in_({from_version, to_version}),
            )
        )
    ).all()
    by_ver = {r.version: r for r in rows}

    from_name, from_recipe, from_def, from_params, from_rules, from_ds_vers, from_file_vers, from_sha = (
        _load_version_payload(canvas, by_ver.get(from_version), from_version)
    )
    to_name, to_recipe, to_def, to_params, to_rules, to_ds_vers, to_file_vers, to_sha = _load_version_payload(
        canvas, by_ver.get(to_version), to_version
    )

    from_nodes = {
        str(n["id"]): n for n in (from_def.get("nodes") or []) if isinstance(n, Mapping) and n.get("id") is not None
    }
    to_nodes = {
        str(n["id"]): n for n in (to_def.get("nodes") or []) if isinstance(n, Mapping) and n.get("id") is not None
    }

    added_nodes: list[p2.CanvasNodeDiffEntry] = []
    removed_nodes: list[p2.CanvasNodeDiffEntry] = []
    modified_nodes: list[p2.CanvasNodeDiffEntry] = []
    for node_id in sorted(set(from_nodes) | set(to_nodes)):
        b_node = from_nodes.get(node_id)
        a_node = to_nodes.get(node_id)
        if b_node is None and a_node is not None:
            added_nodes.append(
                p2.CanvasNodeDiffEntry(
                    node_id=node_id,
                    node_type=str(a_node.get("type", "")),
                    label=str(a_node["label"]) if a_node.get("label") is not None else None,
                    change_type="added",
                    after_type=str(a_node.get("type", "")),
                )
            )
        elif a_node is None and b_node is not None:
            removed_nodes.append(
                p2.CanvasNodeDiffEntry(
                    node_id=node_id,
                    node_type=str(b_node.get("type", "")),
                    label=str(b_node["label"]) if b_node.get("label") is not None else None,
                    change_type="removed",
                    before_type=str(b_node.get("type", "")),
                )
            )
        elif b_node is not None and a_node is not None:
            field_changes = _diff_node_fields(b_node, a_node)
            if field_changes:
                modified_nodes.append(
                    p2.CanvasNodeDiffEntry(
                        node_id=node_id,
                        node_type=str(a_node.get("type", "")),
                        label=str(a_node["label"]) if a_node.get("label") is not None else None,
                        change_type="modified",
                        before_type=str(b_node.get("type", "")),
                        after_type=str(a_node.get("type", "")),
                        field_changes=field_changes,
                    )
                )

    from_edges = {
        str(e["id"]): e for e in (from_def.get("edges") or []) if isinstance(e, Mapping) and e.get("id") is not None
    }
    to_edges = {
        str(e["id"]): e for e in (to_def.get("edges") or []) if isinstance(e, Mapping) and e.get("id") is not None
    }

    def _edge_entry(
        edge: Mapping[str, Any],
        change_type: Literal["added", "removed", "modified"],
    ) -> p2.CanvasEdgeDiffEntry:
        return p2.CanvasEdgeDiffEntry(
            edge_id=str(edge.get("id", "")),
            source=str(edge.get("source", "")),
            source_port=str(edge.get("source_port", "")),
            target=str(edge.get("target", "")),
            target_port=str(edge.get("target_port", "")),
            ordinal=int(edge.get("ordinal", 0)),
            change_type=change_type,
        )

    added_edges: list[p2.CanvasEdgeDiffEntry] = []
    removed_edges: list[p2.CanvasEdgeDiffEntry] = []
    modified_edges: list[p2.CanvasEdgeDiffEntry] = []
    for edge_id in sorted(set(from_edges) | set(to_edges)):
        b_edge = from_edges.get(edge_id)
        a_edge = to_edges.get(edge_id)
        if b_edge is None and a_edge is not None:
            added_edges.append(_edge_entry(a_edge, "added"))
        elif a_edge is None and b_edge is not None:
            removed_edges.append(_edge_entry(b_edge, "removed"))
        elif b_edge is not None and a_edge is not None:
            b_sig = (
                b_edge.get("source"),
                b_edge.get("source_port"),
                b_edge.get("target"),
                b_edge.get("target_port"),
                b_edge.get("ordinal"),
            )
            a_sig = (
                a_edge.get("source"),
                a_edge.get("source_port"),
                a_edge.get("target"),
                a_edge.get("target_port"),
                a_edge.get("ordinal"),
            )
            if b_sig != a_sig:
                modified_edges.append(_edge_entry(a_edge, "modified"))

    from_param_map = {str(p["name"]): str(p.get("kind", "")) for p in from_params if p.get("name") is not None}
    to_param_map = {str(p["name"]): str(p.get("kind", "")) for p in to_params if p.get("name") is not None}
    parameter_changes: list[p2.CanvasParameterDiffEntry] = []
    for p_name in sorted(set(from_param_map) | set(to_param_map)):
        b_kind = from_param_map.get(p_name)
        a_kind = to_param_map.get(p_name)
        if b_kind is None and a_kind is not None:
            parameter_changes.append(p2.CanvasParameterDiffEntry(name=p_name, change_type="added", after_kind=a_kind))
        elif a_kind is None and b_kind is not None:
            parameter_changes.append(
                p2.CanvasParameterDiffEntry(name=p_name, change_type="removed", before_kind=b_kind)
            )
        elif b_kind != a_kind:
            parameter_changes.append(
                p2.CanvasParameterDiffEntry(name=p_name, change_type="modified", before_kind=b_kind, after_kind=a_kind)
            )

    rule_version_changes: list[p2.CanvasRuleVersionDiffEntry] = []
    for r_id in sorted(set(from_rules) | set(to_rules)):
        b_rv = from_rules.get(r_id)
        a_rv = to_rules.get(r_id)
        if b_rv is None and a_rv is not None:
            rule_version_changes.append(
                p2.CanvasRuleVersionDiffEntry(rule_set_id=r_id, change_type="added", to_versions=a_rv)
            )
        elif a_rv is None and b_rv is not None:
            rule_version_changes.append(
                p2.CanvasRuleVersionDiffEntry(rule_set_id=r_id, change_type="removed", from_versions=b_rv)
            )
        elif b_rv != a_rv:
            rule_version_changes.append(
                p2.CanvasRuleVersionDiffEntry(
                    rule_set_id=r_id, change_type="modified", from_versions=b_rv or [], to_versions=a_rv or []
                )
            )

    data_versions_comparable = (
        from_ds_vers is not None and from_file_vers is not None and to_ds_vers is not None and to_file_vers is not None
    )
    dataset_version_changes: list[p2.CanvasDataVersionDiffEntry] = []
    if data_versions_comparable:
        assert from_ds_vers is not None
        assert from_file_vers is not None
        assert to_ds_vers is not None
        assert to_file_vers is not None
        all_ds_keys = sorted(set(from_ds_vers) | set(to_ds_vers) | set(from_file_vers) | set(to_file_vers))
        _, _, visible_ds_names = await _collect_visible_live_dataset_meta(
            ctx, db, {UUID(k) for k in all_ds_keys}, project_id=canvas.project_id
        )
        for ds_key in all_ds_keys:
            b_dv = from_ds_vers.get(ds_key)
            a_dv = to_ds_vers.get(ds_key)
            b_fv = from_file_vers.get(ds_key)
            a_fv = to_file_vers.get(ds_key)
            if b_dv is None and b_fv is None:
                dataset_version_changes.append(
                    p2.CanvasDataVersionDiffEntry(
                        dataset_id=ds_key,
                        dataset_name=visible_ds_names.get(ds_key),
                        change_type="added",
                        to_dataset_version=a_dv,
                        to_file_input_version=a_fv,
                    )
                )
            elif a_dv is None and a_fv is None:
                dataset_version_changes.append(
                    p2.CanvasDataVersionDiffEntry(
                        dataset_id=ds_key,
                        dataset_name=visible_ds_names.get(ds_key),
                        change_type="removed",
                        from_dataset_version=b_dv,
                        from_file_input_version=b_fv,
                    )
                )
            elif b_dv != a_dv or b_fv != a_fv:
                dataset_version_changes.append(
                    p2.CanvasDataVersionDiffEntry(
                        dataset_id=ds_key,
                        dataset_name=visible_ds_names.get(ds_key),
                        change_type="modified",
                        from_dataset_version=b_dv,
                        to_dataset_version=a_dv,
                        from_file_input_version=b_fv,
                        to_file_input_version=a_fv,
                    )
                )

    summary_parts = [
        f"节点：新增 {len(added_nodes)}、删除 {len(removed_nodes)}、修改 {len(modified_nodes)}",
        f"连线：新增 {len(added_edges)}、删除 {len(removed_edges)}、修改 {len(modified_edges)}",
    ]
    if parameter_changes:
        summary_parts.append(f"参数变更 {len(parameter_changes)} 项")
    if rule_version_changes:
        summary_parts.append(f"规则版本变更 {len(rule_version_changes)} 项")
    if not data_versions_comparable:
        summary_parts.append("输入数据版本存在历史未记录项")
    elif dataset_version_changes:
        summary_parts.append(f"输入数据/文件批次版本变更 {len(dataset_version_changes)} 项")
    if from_name != to_name:
        summary_parts.append("画布名称已变更")

    return p2.CanvasVersionDiff(
        canvas_id=canvas.id,
        from_version=from_version,
        to_version=to_version,
        plan_sha256_equal=(from_sha == to_sha),
        from_plan_sha256=from_sha,
        to_plan_sha256=to_sha,
        name_changed=(from_name != to_name),
        from_name=from_name,
        to_name=to_name,
        is_recipe_changed=(from_recipe != to_recipe),
        added_nodes=added_nodes,
        removed_nodes=removed_nodes,
        modified_nodes=modified_nodes,
        added_edges=added_edges,
        removed_edges=removed_edges,
        modified_edges=modified_edges,
        parameter_changes=parameter_changes,
        rule_version_changes=rule_version_changes,
        data_versions_comparable=data_versions_comparable,
        dataset_version_changes=dataset_version_changes,
        summary="；".join(summary_parts),
    )


def _rebuild_python_provenance_unconfirmed(
    definition: Mapping[str, Any],
    *,
    new_version: int,
    actor_account_id: UUID,
) -> dict[str, Any]:
    """为回滚恢复的 Python 节点重建来源记录（同时保持 confirmations 清空，强制重新人工签章确认）。"""
    nodes = definition.get("nodes")
    if not isinstance(nodes, list):
        return {}
    provenance: dict[str, Any] = {}
    for node in nodes:
        if not isinstance(node, Mapping) or node.get("type") != "python":
            continue
        node_id = str(node.get("id", ""))
        cfg = node.get("config") if isinstance(node.get("config"), Mapping) else {}
        code = str(cfg.get("code", ""))
        origin_raw = cfg.get("code_source", "user")
        origin: Literal["user", "ai_draft"] = "ai_draft" if origin_raw == "ai_draft" else "user"
        if node_id:
            provenance[node_id] = dto.PythonProvenance(
                version=new_version,
                author_account_id=actor_account_id,
                code_sha256=digest(code),
                origin=origin,
            ).model_dump(mode="json")
    return provenance


async def rollback_canvas_version(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    canvas_id: UUID,
    payload: p2.CanvasRollbackRequest,
    clock: UtcClock,
) -> p2.CanvasRollbackResult:
    """安全回滚画布至指定历史版本：生成新递增版本号、校验全部目标数据集授权、清空旧 Python 确认签章并写审计。"""
    ctx = (
        await enter_tenant_write_guard(ctx, platform, db, required_permission=ANALYSIS_CANVAS_MANAGE, clock=clock)
    ).ctx
    require_permission(ctx, ANALYSIS_CANVAS_READ)
    actor_account_id = ctx.require_human_account_id("画布回滚仅供员工使用")

    canvas = await db.get(AnalysisCanvas, canvas_id, with_for_update=True)
    if canvas is None:
        raise AppError(ErrorCode.NOT_FOUND, "画布不可用")

    access = await canvas_access(ctx, db, canvas)
    if not access.can_view:
        raise AppError(ErrorCode.NOT_FOUND, "画布不可用")
    if canvas.project_id is not None:
        proj = await evaluate_project_access(db, ctx=ctx, project_id=canvas.project_id)
        if not proj.can_read and not access.via_internal_share:
            raise AppError(ErrorCode.NOT_FOUND, "画布不可用")
        if proj.archived:
            raise AppError(ErrorCode.PERMISSION_DENIED, "已归档项目不可回滚画布版本")
        if not access.can_edit:
            raise AppError(ErrorCode.PERMISSION_DENIED, "当前项目角色或分享权限无权回滚该画布")
    elif not access.can_edit:
        raise AppError(ErrorCode.PERMISSION_DENIED, "无权回滚该画布")

    if canvas.version != payload.expected_version:
        raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "画布已变更，请刷新后重试")

    if payload.target_version == canvas.version:
        raise AppError(ErrorCode.VALIDATION_FAILED, "目标版本与当前版本一致，无需回滚")

    target_snapshot = await db.scalar(
        sa.select(AnalysisCanvasVersion).where(
            AnalysisCanvasVersion.canvas_id == canvas_id,
            AnalysisCanvasVersion.version == payload.target_version,
        )
    )
    if target_snapshot is None:
        raise AppError(ErrorCode.NOT_FOUND, f"画布历史版本 v{payload.target_version} 不存在")

    if _has_python_nodes(canvas.definition) or _has_python_nodes(target_snapshot.definition):
        require_permission(ctx, ANALYSIS_PYTHON_AUTHOR)

    target_ds_ids = extract_dataset_ids_from_definition(target_snapshot.definition) | {
        UUID(str(d)) for d in (target_snapshot.dataset_ids or [])
    }
    if not await check_dependencies_authorized(
        ctx,
        db,
        target_ds_ids,
        project_id=canvas.project_id,
        lock=True,
        required_operation="read",
    ):
        raise AppError(ErrorCode.PERMISSION_DENIED, "目标历史版本依赖的数据集已失效或无权访问，禁止回滚")

    # 校验目标版本引用的规则集未越权指向无权访问的私有项目
    for rule_id_str in extract_rule_versions_from_definition(target_snapshot.definition):
        rule_set = await db.get(AnalysisRuleSet, UUID(rule_id_str))
        if rule_set is not None and rule_set.project_id is not None:
            r_proj = await evaluate_project_access(db, ctx=ctx, project_id=rule_set.project_id)
            if not r_proj.can_read:
                raise AppError(ErrorCode.PERMISSION_DENIED, "目标历史版本引用了无权访问的私有项目规则集，禁止回滚")

    now = read_clock(clock)
    from_version = canvas.version

    # 保留回滚前的当前版本快照（若老画布尚未落快照行，先补记当前版本，绝不丢弃任何历史）
    current_snap_exists = await db.scalar(
        sa.select(AnalysisCanvasVersion.id).where(
            AnalysisCanvasVersion.canvas_id == canvas_id,
            AnalysisCanvasVersion.version == from_version,
        )
    )
    if current_snap_exists is None:
        insp = sa.inspect(canvas)
        raw_updated = None if "updated_at" in insp.unloaded else canvas.updated_at
        # 回滚前为老画布补录缺失的历史基线快照时，严禁用当前在线数据版本回填历史基线，保持未知（NULL）。
        await record_canvas_version_snapshot(
            db,
            canvas=canvas,
            actor_employee_id=canvas.created_by,
            note="回滚前自动补录基线快照",
            created_at=raw_updated or now,
            record_data_versions=False,
        )

    new_version = from_version + 1
    had_confirmations = bool(canvas.confirmations) or _has_python_nodes(target_snapshot.definition)

    canvas.name = target_snapshot.name
    canvas.definition = copy.deepcopy(target_snapshot.definition)
    canvas.parameters = copy.deepcopy(target_snapshot.parameters)
    canvas.is_recipe = target_snapshot.is_recipe
    canvas.version = new_version
    canvas.updated_at = now
    # 安全红线：回滚后强制清空全部 Python 确认签章，防止借历史或过期签章绕过重新确认
    canvas.confirmations = {}
    canvas.python_provenance = _rebuild_python_provenance_unconfirmed(
        target_snapshot.definition,
        new_version=new_version,
        actor_account_id=actor_account_id,
    )

    existing_deps = {dep.dataset_id: dep for dep in canvas.dependencies}
    canvas.dependencies = [
        existing_deps[did] if did in existing_deps else CanvasDataset(canvas_id=canvas.id, dataset_id=did)
        for did in sorted(target_ds_ids)
    ]
    await db.flush()

    new_snapshot = await record_canvas_version_snapshot(
        db,
        canvas=canvas,
        actor_employee_id=ctx.employee_id,
        note=payload.note or f"回滚至版本 v{payload.target_version}",
        restored_from_version=payload.target_version,
        created_at=now,
    )

    rolled_canvas_id = canvas.id
    rolled_plan_sha256 = new_snapshot.plan_sha256
    from app.modules.analysis.crdt_service import (
        advance_canvas_crdt_baseline_in_tx,
        notify_canvas_crdt_baseline_changed,
    )

    crdt_baseline = await advance_canvas_crdt_baseline_in_tx(db, canvas, now=now)

    await write_tenant_audit(
        db,
        action=TenantAuditAction.ANALYSIS_CANVAS_ROLLBACK,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=actor_account_id,
        actor_employee_id=ctx.employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="analysis_canvas",
        target_id=canvas.id,
        detail={
            "canvas_id": str(canvas.id),
            "from_version": from_version,
            "to_version": new_version,
            "restored_from_version": payload.target_version,
        },
    )
    await db.commit()
    if crdt_baseline is not None:
        await notify_canvas_crdt_baseline_changed(
            platform,
            tenant_id=ctx.tenant_id,
            canvas_id=rolled_canvas_id,
            epoch=crdt_baseline[0],
            base_version=crdt_baseline[1],
            reason="rolled_back",
        )

    return p2.CanvasRollbackResult(
        canvas_id=rolled_canvas_id,
        from_version=from_version,
        new_version=new_version,
        restored_from_version=payload.target_version,
        cleared_python_confirmations=had_confirmations,
        plan_sha256=rolled_plan_sha256,
    )


__all__ = [
    "check_dependencies_authorized",
    "compute_canonical_plan_sha256",
    "diff_canvas_versions",
    "extract_dataset_ids_from_definition",
    "extract_rule_versions_from_definition",
    "list_canvas_versions",
    "merge_rule_versions_maps",
    "parse_rule_versions_map",
    "parse_version_int_map",
    "record_canvas_version_snapshot",
    "rollback_canvas_version",
]
