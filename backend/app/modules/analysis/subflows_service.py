"""可复用参数化分析子流程管理服务（P2-03 / #338，Q23）。

严格约束：
1. 禁止子流程定义包含临时零落盘输入（ExcelNode），防止临时输入潜入可复用资产；
2. 禁止自引用及任意深度的嵌套成环，禁止跨项目嵌入他项目私有子流程；
3. 输入/输出端口非空、唯一且绑定子流程内部真实节点，内部有向图无环；
4. 按项目角色（非成员 404，归档或 viewer 403）及全局所有者/画布管理权控制访问，写入走乐观锁与审计。

不注册为 AI 工具：子流程定义变更会影响所有引用该子流程的画布计算逻辑，仅由受控画布/资产管理接口触发。
"""

from __future__ import annotations

import copy
from collections import deque
from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import TenantAuditAction, TenantContext, write_tenant_audit
from app.auth.analysis_access import evaluate_project_access, list_accessible_project_ids
from app.auth.authorization import align_read_grants_to_snapshot
from app.auth.guard import UtcClock, enter_tenant_write_guard, read_clock
from app.auth.permissions import (
    ANALYSIS_CANVAS_MANAGE,
    ANALYSIS_CANVAS_READ,
)
from app.auth.tenant_audit import TenantAuditActorType, TenantAuditOutcome
from app.core.errors import AppError, ErrorCode
from app.db.tenant.analysis import AnalysisRuleSet, AnalysisSubflow
from app.engine.analytics.plan import Parameter
from app.engine.analytics.rules import StandardizationRuleItem
from app.modules.analysis import phase2_assets_schemas as p2
from app.modules.analysis.validation import (
    has_permission,
    require_permission,
    verify_standardize_rule_binding_entries,
)
from app.modules.analysis.versions_service import (
    check_dependencies_authorized,
    extract_dataset_ids_from_definition,
    extract_rule_versions_from_definition,
)

MAX_SUBFLOW_NESTING_DEPTH = 8


def _extract_subflow_refs(definition: Mapping[str, Any]) -> list[tuple[str, UUID]]:
    """提取定义中全部 subflow 节点的 (node_id, subflow_id)；配置非法时立即 Fail-Fast 抛 422。"""
    nodes = definition.get("nodes")
    if not isinstance(nodes, list):
        return []
    refs: list[tuple[str, UUID]] = []
    for node in nodes:
        if not isinstance(node, Mapping) or node.get("type") != "subflow":
            continue
        node_id = str(node.get("id", ""))
        cfg = node.get("config")
        raw_id = cfg.get("subflow_id") if isinstance(cfg, Mapping) else None
        if raw_id is None or not str(raw_id).strip():
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                f"子流程节点「{node_id}」缺少目标子流程编号",
                detail={"reason": "missing_subflow_id", "node_id": node_id},
            )
        try:
            ref_id = UUID(str(raw_id))
        except ValueError:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                f"子流程节点「{node_id}」引用的子流程编号格式无效",
                detail={"reason": "invalid_subflow_id", "node_id": node_id},
            ) from None
        refs.append((node_id, ref_id))
    return refs


def _check_internal_dag(definition: p2.SubflowDefinition) -> set[str]:
    """校验子流程内部节点唯一性、禁止临时 Excel、连线端点合法且构成有向无环图。"""
    node_ids: set[str] = set()
    for node in definition.nodes:
        if node.id in node_ids:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                f"子流程存在重复节点编号：{node.id}",
                detail={"reason": "duplicate_node_id", "node_id": node.id},
            )
        if node.type == "excel":
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "子流程禁止包含临时 Excel 输入节点，请改用输入端口或持久化数据集",
                detail={"reason": "temp_excel_not_allowed_in_subflow", "node_id": node.id},
            )
        node_ids.add(node.id)

    edge_ids: set[str] = set()
    indegree: dict[str, int] = dict.fromkeys(node_ids, 0)
    adjacency: dict[str, list[str]] = {nid: [] for nid in node_ids}
    for edge in definition.edges:
        if edge.id in edge_ids:
            raise AppError(ErrorCode.VALIDATION_FAILED, f"子流程存在重复连线编号：{edge.id}")
        edge_ids.add(edge.id)
        if edge.source not in node_ids or edge.target not in node_ids:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                f"子流程连线「{edge.id}」引用了不存在的节点",
                detail={"reason": "unknown_edge_endpoint", "edge_id": edge.id},
            )
        if edge.source == edge.target:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                f"子流程节点「{edge.source}」禁止自连成环",
                detail={"reason": "subflow_internal_cycle", "node_id": edge.source},
            )
        adjacency[edge.source].append(edge.target)
        indegree[edge.target] += 1

    queue: deque[str] = deque(nid for nid, deg in indegree.items() if deg == 0)
    visited = 0
    while queue:
        cur = queue.popleft()
        visited += 1
        for nxt in adjacency[cur]:
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                queue.append(nxt)
    if visited != len(node_ids):
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "子流程内部节点连线存在循环依赖，无法保存",
            detail={"reason": "subflow_internal_cycle"},
        )
    return node_ids


def _validate_ports_and_parameters(
    *,
    node_ids: set[str],
    input_ports: Sequence[p2.SubflowPortSpec],
    output_ports: Sequence[p2.SubflowPortSpec],
    parameters: Sequence[Parameter],
) -> None:
    if not input_ports:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "子流程必须至少声明一个输入端口",
            detail={"reason": "empty_input_ports"},
        )
    if not output_ports:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "子流程必须至少声明一个输出端口",
            detail={"reason": "empty_output_ports"},
        )

    for label_cn, ports in (("输入", input_ports), ("输出", output_ports)):
        seen_names: set[str] = set()
        for port in ports:
            if not port.label.strip():
                raise AppError(ErrorCode.VALIDATION_FAILED, f"子流程{label_cn}端口名称不能为空")
            if port.name in seen_names:
                raise AppError(
                    ErrorCode.VALIDATION_FAILED,
                    f"子流程{label_cn}端口标识重复：{port.name}",
                    detail={"reason": "duplicate_port_name", "port": port.name},
                )
            seen_names.add(port.name)
            if port.node_id not in node_ids:
                raise AppError(
                    ErrorCode.VALIDATION_FAILED,
                    f"子流程{label_cn}端口「{port.name}」绑定了不存在的内部节点「{port.node_id}」",
                    detail={"reason": "invalid_port_node", "port": port.name, "node_id": port.node_id},
                )

    param_names = [p.name for p in parameters]
    if len(set(param_names)) != len(param_names):
        raise AppError(ErrorCode.VALIDATION_FAILED, "子流程参数名称不能重复")


async def _validate_nested_subflows_and_collect_rules(
    ctx: TenantContext,
    db: AsyncSession,
    *,
    current_subflow_id: UUID | None,
    target_project_id: UUID | None,
    definition_dict: Mapping[str, Any],
) -> dict[str, int]:
    """递归校验嵌套子流程无自引用/无环/不超层深/不跨私有项目泄漏/不含临时 Excel，并合并规则版本依赖。"""
    merged_rules = extract_rule_versions_from_definition(definition_dict)
    raw_nodes = definition_dict.get("nodes")
    if isinstance(raw_nodes, list):
        inline_bindings: list[tuple[str, UUID, int | None, list[StandardizationRuleItem]]] = []
        for node in raw_nodes:
            if not isinstance(node, Mapping) or node.get("type") != "standardize":
                continue
            cfg = node.get("config")
            if not isinstance(cfg, Mapping) or not cfg.get("rule_set_id") or not isinstance(cfg.get("rules"), list):
                continue
            node_id = str(node.get("id", "standardize"))
            try:
                rs_id = UUID(str(cfg["rule_set_id"]))
                raw_ver = cfg.get("rule_version")
                ver = int(raw_ver) if isinstance(raw_ver, int) and not isinstance(raw_ver, bool) else None
                parsed_rules = [StandardizationRuleItem.model_validate(item) for item in cfg["rules"]]
            except (ValueError, TypeError) as exc:
                raise AppError(
                    ErrorCode.VALIDATION_FAILED,
                    f"子流程标准化节点「{node_id}」规则绑定配置无效",
                    detail={"reason": "invalid_subflow_standardize_rule_binding", "node_id": node_id},
                ) from exc
            inline_bindings.append((node_id, rs_id, ver, parsed_rules))
        if inline_bindings:
            await verify_standardize_rule_binding_entries(ctx, db, inline_bindings)
    initial_refs = _extract_subflow_refs(definition_dict)
    if not initial_refs:
        return merged_rules

    loaded_cache: dict[UUID, AnalysisSubflow] = {}
    project_read_cache: dict[UUID, bool] = {}

    async def _walk(refs: Sequence[tuple[str, UUID]], path: tuple[UUID, ...], depth: int) -> None:
        if depth > MAX_SUBFLOW_NESTING_DEPTH:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                f"子流程嵌套层级超过上限（最多 {MAX_SUBFLOW_NESTING_DEPTH} 层）",
                detail={"reason": "subflow_max_depth_exceeded"},
            )
        for node_id, ref_id in refs:
            if current_subflow_id is not None and ref_id == current_subflow_id:
                raise AppError(
                    ErrorCode.VALIDATION_FAILED,
                    "检测到子流程循环引用，禁止自引用或嵌套成环",
                    detail={"reason": "subflow_cycle_detected", "node_id": node_id, "subflow_id": str(ref_id)},
                )
            if ref_id in path:
                raise AppError(
                    ErrorCode.VALIDATION_FAILED,
                    "检测到子流程嵌套成环，禁止循环引用",
                    detail={"reason": "subflow_cycle_detected", "node_id": node_id, "subflow_id": str(ref_id)},
                )

            ref_row = loaded_cache.get(ref_id)
            if ref_row is None:
                fetched = await db.get(AnalysisSubflow, ref_id)
                if fetched is None:
                    raise AppError(
                        ErrorCode.VALIDATION_FAILED,
                        "引用的子流程不存在",
                        detail={"reason": "subflow_not_found", "node_id": node_id, "subflow_id": str(ref_id)},
                    )
                loaded_cache[ref_id] = fetched
                ref_row = fetched

            if ref_row.project_id is not None:
                can_read_proj = project_read_cache.get(ref_row.project_id)
                if can_read_proj is None:
                    can_read_proj = (await evaluate_project_access(db, ctx=ctx, project_id=ref_row.project_id)).can_read
                    project_read_cache[ref_row.project_id] = can_read_proj
                if not can_read_proj:
                    raise AppError(
                        ErrorCode.VALIDATION_FAILED,
                        "引用的子流程不存在",
                        detail={"reason": "subflow_not_found", "node_id": node_id, "subflow_id": str(ref_id)},
                    )
                if ref_row.project_id != target_project_id:
                    raise AppError(
                        ErrorCode.PERMISSION_DENIED,
                        "禁止跨项目嵌入其他项目的私有子流程，请改用同项目或全局子流程",
                        detail={"reason": "cross_project_subflow_forbidden", "subflow_id": str(ref_id)},
                    )

            ref_def = ref_row.definition if isinstance(ref_row.definition, Mapping) else {}
            ref_nodes_val = ref_def.get("nodes")
            ref_nodes: list[Any] = ref_nodes_val if isinstance(ref_nodes_val, list) else []
            if any(isinstance(n, Mapping) and n.get("type") == "excel" for n in ref_nodes):
                raise AppError(
                    ErrorCode.VALIDATION_FAILED,
                    "引用的子流程包含临时 Excel 节点，禁止嵌套复用",
                    detail={"reason": "temp_excel_not_allowed_in_subflow", "subflow_id": str(ref_id)},
                )

            for r_id, r_ver in extract_rule_versions_from_definition(ref_def).items():
                merged_rules[r_id] = max(merged_rules.get(r_id, 0), r_ver)
            if isinstance(ref_row.rule_versions, Mapping):
                for r_id, r_ver in ref_row.rule_versions.items():
                    if isinstance(r_ver, int) and not isinstance(r_ver, bool) and r_ver >= 1:
                        merged_rules[str(r_id)] = max(merged_rules.get(str(r_id), 0), r_ver)

            child_refs = _extract_subflow_refs(ref_def)
            if child_refs:
                await _walk(child_refs, (*path, ref_id), depth + 1)

    start_path = (current_subflow_id,) if current_subflow_id is not None else ()
    await _walk(initial_refs, start_path, 1)
    return {k: merged_rules[k] for k in sorted(merged_rules)}


async def _validate_subflow_payload(
    ctx: TenantContext,
    db: AsyncSession,
    *,
    current_subflow_id: UUID | None,
    target_project_id: UUID | None,
    definition: p2.SubflowDefinition,
    input_ports: Sequence[p2.SubflowPortSpec],
    output_ports: Sequence[p2.SubflowPortSpec],
    parameters: Sequence[Parameter],
) -> dict[str, int]:
    node_ids = _check_internal_dag(definition)
    _validate_ports_and_parameters(
        node_ids=node_ids,
        input_ports=input_ports,
        output_ports=output_ports,
        parameters=parameters,
    )

    if any(node.type == "python" for node in definition.nodes):
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "子流程暂不支持内嵌 Python 节点，请在主画布使用顶层 Python 节点并逐项确认",
            detail={"reason": "python_not_allowed_in_subflow"},
        )

    definition_dict = definition.model_dump(mode="json")
    ds_ids = extract_dataset_ids_from_definition(definition_dict)
    if ds_ids and not await check_dependencies_authorized(
        ctx, db, ds_ids, project_id=target_project_id, lock=True, required_operation="read"
    ):
        raise AppError(ErrorCode.PERMISSION_DENIED, "子流程引用的数据集不可用或无权访问")

    merged_rules = await _validate_nested_subflows_and_collect_rules(
        ctx,
        db,
        current_subflow_id=current_subflow_id,
        target_project_id=target_project_id,
        definition_dict=definition_dict,
    )

    # 校验引用的规则集未越权指向无权查看的私有项目
    for rule_id_str in merged_rules:
        rule_set = await db.get(AnalysisRuleSet, UUID(rule_id_str))
        if rule_set is not None and rule_set.project_id is not None:
            r_proj = await evaluate_project_access(db, ctx=ctx, project_id=rule_set.project_id)
            if not r_proj.can_read:
                raise AppError(ErrorCode.PERMISSION_DENIED, "子流程引用了无权访问的私有项目规则集")

    return merged_rules


def _can_edit_subflow_sync(ctx: TenantContext, row: AnalysisSubflow, *, project_can_edit: bool) -> bool:
    if ctx.is_support_session or ctx.is_service_account or not has_permission(ctx, ANALYSIS_CANVAS_MANAGE):
        return False
    if row.project_id is not None:
        return project_can_edit
    return row.owner_employee_id == ctx.employee_id or has_permission(ctx, ANALYSIS_CANVAS_MANAGE)


def _row_to_subflow_item(row: AnalysisSubflow, *, can_edit: bool) -> p2.SubflowItem:
    return p2.SubflowItem(
        id=row.id,
        project_id=row.project_id,
        name=row.name,
        description=row.description,
        version=row.version,
        input_ports=[p2.SubflowPortSpec.model_validate(p) for p in (row.input_ports or [])],
        output_ports=[p2.SubflowPortSpec.model_validate(p) for p in (row.output_ports or [])],
        parameters=[Parameter.model_validate(p) for p in (row.parameters or [])],
        definition=p2.SubflowDefinition.model_validate(row.definition),
        rule_versions={str(k): int(v) for k, v in (row.rule_versions or {}).items()},
        owner_employee_id=row.owner_employee_id,
        can_edit=can_edit,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


async def list_subflows(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    project_id: UUID | None = None,
    standalone_only: bool = False,
) -> p2.SubflowList:
    """列出当前用户有权查看的可复用参数化子流程。"""
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
    if ctx.is_support_session or ctx.is_service_account:
        raise AppError(ErrorCode.PERMISSION_DENIED, "分析子流程仅供本租户员工查看")
    require_permission(ctx, ANALYSIS_CANVAS_READ)

    if project_id is not None and standalone_only:
        raise AppError(ErrorCode.VALIDATION_FAILED, "不能同时按项目与全局范围筛选子流程")

    can_create = has_permission(ctx, ANALYSIS_CANVAS_MANAGE)
    if project_id is not None:
        proj = await evaluate_project_access(db, ctx=ctx, project_id=project_id)
        if not proj.can_read:
            raise AppError(ErrorCode.NOT_FOUND, "分析项目不存在")
        can_create = can_create and proj.can_edit_assets

    accessible_projects = await list_accessible_project_ids(db, ctx=ctx)

    stmt = sa.select(AnalysisSubflow).order_by(AnalysisSubflow.updated_at.desc(), AnalysisSubflow.id.asc())
    if project_id is not None:
        stmt = stmt.where(AnalysisSubflow.project_id == project_id)
    elif standalone_only:
        stmt = stmt.where(AnalysisSubflow.project_id.is_(None))
    rows = (await db.scalars(stmt)).all()

    proj_edit_cache: dict[UUID, bool] = {}
    items: list[p2.SubflowItem] = []
    for row in rows:
        if row.project_id is not None and row.project_id not in accessible_projects:
            continue
        proj_can_edit = False
        if row.project_id is not None:
            if row.project_id not in proj_edit_cache:
                proj_edit_cache[row.project_id] = (
                    await evaluate_project_access(db, ctx=ctx, project_id=row.project_id)
                ).can_edit_assets
            proj_can_edit = proj_edit_cache[row.project_id]
        items.append(
            _row_to_subflow_item(row, can_edit=_can_edit_subflow_sync(ctx, row, project_can_edit=proj_can_edit))
        )
    return p2.SubflowList(items=items, can_create=can_create)


async def get_subflow(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    subflow_id: UUID,
) -> p2.SubflowItem:
    """获取单个可复用参数化子流程详情。"""
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
    if ctx.is_support_session or ctx.is_service_account:
        raise AppError(ErrorCode.PERMISSION_DENIED, "分析子流程仅供本租户员工查看")
    require_permission(ctx, ANALYSIS_CANVAS_READ)

    row = await db.get(AnalysisSubflow, subflow_id)
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "分析子流程不存在")
    proj_can_edit = False
    if row.project_id is not None:
        proj = await evaluate_project_access(db, ctx=ctx, project_id=row.project_id)
        if not proj.can_read:
            raise AppError(ErrorCode.NOT_FOUND, "分析子流程不存在")
        proj_can_edit = proj.can_edit_assets
    return _row_to_subflow_item(row, can_edit=_can_edit_subflow_sync(ctx, row, project_can_edit=proj_can_edit))


async def create_subflow(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    payload: p2.SubflowCreate,
    clock: UtcClock,
) -> p2.SubflowChange:
    """新建可复用参数化子流程：严禁临时 Excel、防循环引用、端口校验并写审计。"""
    ctx = (
        await enter_tenant_write_guard(ctx, platform, db, required_permission=ANALYSIS_CANVAS_MANAGE, clock=clock)
    ).ctx
    require_permission(ctx, ANALYSIS_CANVAS_READ)
    actor_account_id = ctx.require_human_account_id("分析子流程仅供员工管理")

    if payload.project_id is not None:
        proj = await evaluate_project_access(db, ctx=ctx, project_id=payload.project_id)
        if not proj.can_read:
            raise AppError(ErrorCode.NOT_FOUND, "分析项目不存在")
        if proj.archived or not proj.can_edit_assets:
            raise AppError(ErrorCode.PERMISSION_DENIED, "当前项目角色或归档状态不允许创建子流程")

    rule_versions = await _validate_subflow_payload(
        ctx,
        db,
        current_subflow_id=None,
        target_project_id=payload.project_id,
        definition=payload.definition,
        input_ports=payload.input_ports,
        output_ports=payload.output_ports,
        parameters=payload.parameters,
    )

    now = read_clock(clock)
    row = AnalysisSubflow(
        id=uuid4(),
        project_id=payload.project_id,
        name=payload.name.strip(),
        description=payload.description,
        version=1,
        input_ports=[p.model_dump(mode="json") for p in payload.input_ports],
        output_ports=[p.model_dump(mode="json") for p in payload.output_ports],
        parameters=[p.model_dump(mode="json") for p in payload.parameters],
        definition=payload.definition.model_dump(mode="json"),
        rule_versions=rule_versions,
        owner_employee_id=ctx.employee_id,
        created_at=now,
        updated_at=now,
    )
    db.add(row)
    await db.flush()

    await write_tenant_audit(
        db,
        action=TenantAuditAction.ANALYSIS_SUBFLOW_WRITE,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=actor_account_id,
        actor_employee_id=ctx.employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="analysis_subflow",
        target_id=row.id,
        detail={
            "subflow_id": str(row.id),
            "version": row.version,
            "operation": "create",
            "name": row.name,
        },
    )
    await db.commit()
    return p2.SubflowChange(id=row.id, version=row.version)


async def _lock_writable_subflow(
    ctx: TenantContext,
    db: AsyncSession,
    *,
    subflow_id: UUID,
    expected_version: int,
) -> AnalysisSubflow:
    row = await db.get(AnalysisSubflow, subflow_id, with_for_update=True)
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "分析子流程不存在")
    if row.project_id is not None:
        proj = await evaluate_project_access(db, ctx=ctx, project_id=row.project_id)
        if not proj.can_read:
            raise AppError(ErrorCode.NOT_FOUND, "分析子流程不存在")
        if proj.archived or not proj.can_edit_assets:
            raise AppError(ErrorCode.PERMISSION_DENIED, "当前项目角色或归档状态不允许修改子流程")
    elif row.owner_employee_id != ctx.employee_id and not has_permission(ctx, ANALYSIS_CANVAS_MANAGE):
        raise AppError(ErrorCode.PERMISSION_DENIED, "仅子流程所有者或画布管理员可修改全局子流程")

    if row.version != expected_version:
        raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "分析子流程已变更，请刷新后重试")
    return row


async def update_subflow(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    subflow_id: UUID,
    payload: p2.SubflowUpdate,
    clock: UtcClock,
) -> p2.SubflowChange:
    """更新子流程定义、端口或参数（校验乐观锁、防临时 Excel、防自引用与嵌套成环）并写审计。"""
    ctx = (
        await enter_tenant_write_guard(ctx, platform, db, required_permission=ANALYSIS_CANVAS_MANAGE, clock=clock)
    ).ctx
    require_permission(ctx, ANALYSIS_CANVAS_READ)
    actor_account_id = ctx.require_human_account_id("分析子流程仅供员工管理")

    row = await _lock_writable_subflow(ctx, db, subflow_id=subflow_id, expected_version=payload.expected_version)

    next_definition = (
        payload.definition
        if payload.definition is not None
        else p2.SubflowDefinition.model_validate(copy.deepcopy(row.definition))
    )
    next_input_ports = (
        payload.input_ports
        if payload.input_ports is not None
        else [p2.SubflowPortSpec.model_validate(p) for p in (row.input_ports or [])]
    )
    next_output_ports = (
        payload.output_ports
        if payload.output_ports is not None
        else [p2.SubflowPortSpec.model_validate(p) for p in (row.output_ports or [])]
    )
    next_parameters = (
        payload.parameters
        if payload.parameters is not None
        else [Parameter.model_validate(p) for p in (row.parameters or [])]
    )

    rule_versions = await _validate_subflow_payload(
        ctx,
        db,
        current_subflow_id=row.id,
        target_project_id=row.project_id,
        definition=next_definition,
        input_ports=next_input_ports,
        output_ports=next_output_ports,
        parameters=next_parameters,
    )

    now = read_clock(clock)
    if payload.name is not None:
        row.name = payload.name.strip()
    if "description" in payload.model_fields_set:
        row.description = payload.description
    row.input_ports = [p.model_dump(mode="json") for p in next_input_ports]
    row.output_ports = [p.model_dump(mode="json") for p in next_output_ports]
    row.parameters = [p.model_dump(mode="json") for p in next_parameters]
    row.definition = next_definition.model_dump(mode="json")
    row.rule_versions = rule_versions
    row.version += 1
    row.updated_at = now
    await db.flush()

    await write_tenant_audit(
        db,
        action=TenantAuditAction.ANALYSIS_SUBFLOW_WRITE,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=actor_account_id,
        actor_employee_id=ctx.employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="analysis_subflow",
        target_id=row.id,
        detail={
            "subflow_id": str(row.id),
            "version": row.version,
            "operation": "update",
            "name": row.name,
        },
    )
    await db.commit()
    return p2.SubflowChange(id=row.id, version=row.version)


async def delete_subflow(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    subflow_id: UUID,
    expected_version: int,
    clock: UtcClock,
) -> p2.SubflowChange:
    """删除可复用参数化子流程并写审计（校验乐观锁与项目角色/所有者权限）。"""
    ctx = (
        await enter_tenant_write_guard(ctx, platform, db, required_permission=ANALYSIS_CANVAS_MANAGE, clock=clock)
    ).ctx
    require_permission(ctx, ANALYSIS_CANVAS_READ)
    actor_account_id = ctx.require_human_account_id("分析子流程仅供员工管理")

    row = await _lock_writable_subflow(ctx, db, subflow_id=subflow_id, expected_version=expected_version)
    deleted_id = row.id
    deleted_ver = row.version
    deleted_name = row.name

    await db.delete(row)
    await db.flush()

    await write_tenant_audit(
        db,
        action=TenantAuditAction.ANALYSIS_SUBFLOW_WRITE,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=actor_account_id,
        actor_employee_id=ctx.employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="analysis_subflow",
        target_id=deleted_id,
        detail={
            "subflow_id": str(deleted_id),
            "version": deleted_ver,
            "operation": "delete",
            "name": deleted_name,
        },
    )
    await db.commit()
    return p2.SubflowChange(id=deleted_id, version=deleted_ver)


__all__ = [
    "create_subflow",
    "delete_subflow",
    "get_subflow",
    "list_subflows",
    "update_subflow",
]
