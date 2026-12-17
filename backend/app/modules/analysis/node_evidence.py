"""纯函数式节点结构化计算依据构造器（严格不含任何业务原始行数据，不单独注册 AI 工具）。"""

import hashlib
import json
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal
from uuid import UUID

from app.ai.protocol import CalculationEvidenceRef, CalculationSourceVersionRef
from app.engine.analytics.advanced_stats import (
    AnovaTestNode,
    CohortRetentionNode,
    CrosstabAnalysisNode,
    HypothesisTestNode,
    WeightedStatsNode,
)
from app.engine.analytics.graph import Address, PlanGraph
from app.engine.analytics.ml_ops import (
    AnomalyDetectNode,
    AssociationRulesNode,
    MlClusterNode,
    MlSupervisedNode,
    TsForecastNode,
)
from app.engine.analytics.nodes import (
    AggregateNode,
    ChartNode,
    DatasetNode,
    ExcelNode,
    FilterNode,
    FormulaNode,
    JoinNode,
    LookupNode,
    Node,
    OrgMatchNode,
    OutputNode,
    PythonNode,
    RatioNode,
    SelectNode,
    SortNode,
    SourceNode,
    SplitNode,
    SqlNode,
    StandardizeNode,
    SubflowNode,
    UnionNode,
    WindowStatsNode,
)
from app.engine.analytics.plan import Edge, Plan, State, digest, summarize_subflow_steps
from app.engine.analytics.processing import (
    CleanNode,
    ConvertNode,
    DeduplicateNode,
    DropEmptyNode,
    MissingNode,
    SplitMergeColumnsNode,
    TrimNode,
    UniqueNode,
)
from app.engine.analytics.sandbox import Limits
from app.engine.analytics.stats import METRIC_LABELS
from app.modules.analysis.schemas import (
    ExecutionMode,
    NodeEvidence,
    SourceEvidenceKind,
    SourceVersionRef,
)

_DETAIL_DISPLAY_LIMIT = 50
_MAX_COLUMN_PREVIEW = 12

_KIND_LABELS: dict[SourceEvidenceKind, str] = {
    "employees": "员工组织视图",
    "departments": "部门组织视图",
    "external": "实时只读外部库表",
    "file": "持久文件数据集",
    "derived": "显式派生数据集",
    "excel": "临时本地表格",
}

_AGG_OP_LABELS: dict[str, str] = {
    "count": "计数",
    "distinct_person": "去重人数",
    "sum": "求和",
    "avg": "平均值",
}

_COMPARE_OP_LABELS: dict[str, str] = {
    "eq": "=",
    "ne": "!=",
    "gt": ">",
    "ge": ">=",
    "lt": "<",
    "le": "<=",
    "in": "属于（多选）",
    "not_in": "不属于（多选）",
}

_CHART_TYPE_LABELS: dict[str, str] = {
    "bar": "柱状图",
    "line": "折线图",
    "pie": "饼图",
    "table": "表格",
    "scatter": "散点图",
    "heatmap": "数值热力矩阵（非地图）",
    "funnel": "漏斗图",
    "boxplot": "箱线图",
    "kpi": "指标卡",
}

_JOIN_HOW_LABELS: dict[str, str] = {
    "inner": "内连接",
    "left": "左连接",
    "right": "右连接",
    "full": "全连接",
}

_CLEAN_ACTION_LABELS: dict[str, str] = {
    "regex_replace": "正则替换",
    "regex_extract": "正则提取",
    "outlier_flag": "异常值标记",
}

_RULE_KIND_LABELS: dict[str, str] = {
    "exact_map": "精确映射",
    "normalize": "文本归一化",
    "regex_replace": "正则替换",
    "fuzzy_synonym": "模糊同义词匹配",
}

_DISPLAY_LABELS: dict[str, str] = {
    "table": "表格",
    "chart": "图表",
    "pivot": "透视表",
}

_TRIM_SIDE_LABELS: dict[str, str] = {
    "both": "两端",
    "start": "开头",
    "end": "结尾",
}

_CONVERT_TARGET_LABELS: dict[str, str] = {
    "date": "日期",
    "integer": "整数",
    "float": "小数",
    "text": "文本",
}

_MISSING_ACTION_LABELS: dict[str, str] = {
    "reject": "遇空报错",
    "drop": "移除空值行",
    "zero": "空值填零",
    "empty": "空值填空文本",
}


@dataclass(frozen=True, slots=True)
class EvidenceContext:
    """单次运行或校验共享的只读核查上下文（不携带任何业务行）。"""

    run_id: str
    execution_mode: ExecutionMode
    source_refs: Mapping[UUID, SourceVersionRef] = field(default_factory=dict)
    sample_size: int | None = None
    source_full_counts: Mapping[UUID, int] = field(default_factory=dict)
    canvas_version: int | None = None
    plan_digest: str | None = None
    rule_versions: Mapping[UUID, int] = field(default_factory=dict)


def compute_plan_digest(plan: Plan) -> str:
    """对分析画布或工作副本规范化定义计算确定性 SHA-256 摘要（防同名草稿节点错位）。"""
    canonical = json.dumps(plan.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _collect_ancestor_ports(graph: PlanGraph, target_node_id: str, target_port: str) -> dict[str, list[str]]:
    """沿真实边 (edge.source, edge.source_port) 逆向追溯目标端口依赖的全部上游节点及其真实输出端口集合。"""
    ports_by_node: dict[str, list[str]] = {target_node_id: [target_port]}
    visited_nodes: set[str] = set()
    stack: list[str] = [target_node_id]
    while stack:
        current = stack.pop()
        if current in visited_nodes:
            continue
        visited_nodes.add(current)
        for edge in graph.inputs.get(current, ()):
            bucket = ports_by_node.setdefault(edge.source, [])
            if edge.source_port not in bucket:
                bucket.append(edge.source_port)
            stack.append(edge.source)
    return ports_by_node


def _record_traced_rule_version(
    locked_buckets: dict[str, set[int]],
    unlocked_keys: set[str],
    rid: UUID,
    raw_ver: object,
    resolved_map: Mapping[UUID, int],
) -> None:
    key = str(rid)
    if raw_ver is not None:
        if not isinstance(raw_ver, int) or isinstance(raw_ver, bool) or raw_ver < 1:
            raise ValueError(f"标准化节点包含非法规则版本号：{raw_ver!r}")
        locked_buckets.setdefault(key, set()).add(int(raw_ver))
    elif rid in resolved_map:
        resolved_ver = resolved_map[rid]
        if not isinstance(resolved_ver, int) or isinstance(resolved_ver, bool) or resolved_ver < 1:
            raise ValueError(f"运行期解析的规则版本号非法：{resolved_ver!r}")
        locked_buckets.setdefault(key, set()).add(int(resolved_ver))
    else:
        unlocked_keys.add(key)


def _trace_subflow_steps_rule_versions(
    steps: Sequence[object],
    locked_buckets: dict[str, set[int]],
    unlocked_keys: set[str],
    resolved_map: Mapping[UUID, int],
    *,
    depth: int = 0,
) -> None:
    if depth > 16:
        raise ValueError("子流程嵌套层级超过上限（最多 16 层）")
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
                raise ValueError(f"子流程标准化步骤包含非法 rule_set_id：{raw_rid!r}")
            try:
                rid_uuid = UUID(raw_rid.strip())
            except ValueError as exc:
                raise ValueError(f"子流程标准化步骤包含无效 UUID rule_set_id：{raw_rid!r}") from exc
            _record_traced_rule_version(
                locked_buckets, unlocked_keys, rid_uuid, sub_cfg.get("rule_version"), resolved_map
            )
        elif sub_type == "subflow":
            nested_steps = sub_cfg.get("steps")
            if isinstance(nested_steps, Sequence) and not isinstance(nested_steps, (str, bytes)):
                _trace_subflow_steps_rule_versions(
                    nested_steps, locked_buckets, unlocked_keys, resolved_map, depth=depth + 1
                )


def trace_rule_versions(
    graph: PlanGraph,
    node: Node,
    resolved_rule_versions: Mapping[UUID, int] | None = None,
    *,
    port: str = "output",
) -> dict[str, list[int | None]]:
    """按上游血缘递归追溯本节点实际使用的标准化规则集版本列表（保留同规则集多版本与子流程内嵌版本，无依据记 None）。"""
    ancestor_ports = _collect_ancestor_ports(graph, node.id, port)
    locked_buckets: dict[str, set[int]] = {}
    unlocked_keys: set[str] = set()
    resolved_map = resolved_rule_versions or {}
    for candidate in graph.order:
        if candidate.id not in ancestor_ports:
            continue
        if isinstance(candidate, StandardizeNode) and candidate.config.rule_set_id is not None:
            _record_traced_rule_version(
                locked_buckets,
                unlocked_keys,
                candidate.config.rule_set_id,
                candidate.config.rule_version,
                resolved_map,
            )
        elif isinstance(candidate, SubflowNode):
            _trace_subflow_steps_rule_versions(candidate.config.steps, locked_buckets, unlocked_keys, resolved_map)

    all_keys = sorted(set(locked_buckets) | unlocked_keys)
    versions: dict[str, list[int | None]] = {}
    for key in all_keys:
        items: list[int | None] = [*sorted(locked_buckets.get(key, ()))]
        if key in unlocked_keys:
            items.append(None)
        versions[key] = items
    return versions


def build_lineage_caliber_summary(
    graph: PlanGraph,
    node: Node,
    *,
    port: str,
    source_refs: Mapping[UUID, SourceVersionRef],
    max_entries: int = 12,
) -> list[str]:
    """按拓扑顺序与真实边 source_port 汇总上游至本节点的去重/筛选/分流/组合/标准化/聚合口径链路（绝不含行值）。"""
    ancestor_ports = _collect_ancestor_ports(graph, node.id, port)
    entries: list[str] = []
    for candidate in graph.order:
        consumed_ports = ancestor_ports.get(candidate.id)
        if not consumed_ports:
            continue
        if isinstance(candidate, SourceNode):
            continue
        for c_port in consumed_ports:
            c_state = graph.states.get((candidate.id, c_port))
            c_cols = list(c_state.shape.view.frame.columns) if c_state is not None else []
            c_sources = trace_source_versions(graph, candidate, c_port, source_refs)
            node_lines = summarize_node_logic(
                candidate,
                port=c_port,
                incoming_edges=graph.inputs.get(candidate.id, ()),
                output_columns=c_cols,
                source_versions=c_sources,
            )
            port_suffix = f":{c_port}" if len(candidate.info.outputs) > 1 else ""
            prefix = f"[{candidate.id}{port_suffix}] "
            for line in node_lines:
                cleaned = line.strip()
                if cleaned:
                    entries.append(f"{prefix}{cleaned}"[:220])
    if len(entries) > max_entries:
        return entries[-max_entries:]
    return entries


def build_suppression_notice(
    *,
    suppressed: bool,
    small_groups: int,
    min_group_size: int,
) -> str | None:
    """构造小样本保护抑制说明（严格不含任何被抑制分组名称或数值）。"""
    if suppressed:
        return (
            f"已触发涉人小样本保护（最小分组阈值 {min_group_size} 人，共抑制 {small_groups} 个小样本分组），"
            "相关分组数值已隐藏为「—」且不可推算。"
        )
    if small_groups > 0:
        return (
            f"另有 {small_groups} 个小样本分组（<{min_group_size} 人）已按涉人小样本保护规则抑制，未纳入可见汇总结果。"
        )
    return None


def build_calculation_evidence_ref(
    *,
    run_id: UUID,
    graph: PlanGraph,
    node: Node,
    port: str,
    plan_digest: str,
    canvas_version: int | None,
    source_versions: Sequence[SourceVersionRef],
    source_refs: Mapping[UUID, SourceVersionRef],
    live_rule_versions: Mapping[UUID, int] | None = None,
    scope_kind: Literal["full", "sample", "detail_slice"] = "full",
    sample_limitation: str | None = None,
    suppressed: bool = False,
    small_groups: int = 0,
    min_group_size: int = 5,
    numerator: str | None = None,
    denominator: str | None = None,
    unit: str | None = None,
    max_caliber_entries: int = 12,
) -> CalculationEvidenceRef:
    """由真实已执行分析引擎结果构造不可伪造的全链路计算证据索引。"""
    source_items: list[CalculationSourceVersionRef] = []
    excel_node_ids = [n.id for n in graph.order if isinstance(n, ExcelNode)]
    excel_idx = 0
    for ref in source_versions:
        if ref.dataset_id is not None:
            src_id: str | None = f"dataset:{ref.dataset_id}"
        elif ref.kind == "excel" and excel_idx < len(excel_node_ids):
            src_id = f"excel:{excel_node_ids[excel_idx]}"
            excel_idx += 1
        else:
            src_id = None
        source_items.append(
            CalculationSourceVersionRef(
                source_id=src_id,
                name=ref.name[:200],
                kind=ref.kind,
                version=ref.version,
                input_version=ref.input_version,
                snapshot_reproducible=ref.snapshot_reproducible,
            )
        )
    rule_vers = trace_rule_versions(graph, node, live_rule_versions, port=port)
    caliber = build_lineage_caliber_summary(
        graph,
        node,
        port=port,
        source_refs=source_refs,
        max_entries=max_caliber_entries,
    )
    notice = build_suppression_notice(
        suppressed=suppressed,
        small_groups=small_groups,
        min_group_size=min_group_size,
    )
    return CalculationEvidenceRef(
        run_id=run_id,
        node_id=node.id,
        port=port,
        node_type=node.type,
        canvas_version=canvas_version,
        plan_digest=plan_digest,
        source_versions=source_items,
        rule_versions=rule_vers,
        caliber_summary=caliber,
        numerator=numerator,
        denominator=denominator,
        unit=unit,
        scope_kind=scope_kind,
        sample_limitation=sample_limitation[:300] if sample_limitation else None,
        suppressed=suppressed,
        small_groups=max(0, int(small_groups)),
        suppression_notice=notice,
    )


def build_source_version_ref(
    *,
    dataset_id: UUID | None,
    name: str,
    kind: SourceEvidenceKind,
    version: int | None,
    input_version: int | None,
) -> SourceVersionRef:
    """构造来源版本与快照可复现性说明（遵循 ADR 0024：实时只读库表严禁宣称可重现历史数值）。"""
    if kind == "file":
        note = (
            f"持久文件数据集（输入版本 v{input_version}），同输入版本下可复算"
            if input_version is not None
            else "持久文件数据集，按已保存批次版本可复算"
        )
        return SourceVersionRef(
            dataset_id=dataset_id,
            name=name,
            kind=kind,
            version=version,
            input_version=input_version,
            snapshot_reproducible=True,
            reproducibility_note=note,
        )
    if kind == "derived":
        note = (
            f"显式派生数据集（快照版本 v{input_version}），同快照版本及上游授权有效时可复算"
            if input_version is not None
            else "显式派生数据集，按已保存派生快照及上游授权可复算"
        )
        return SourceVersionRef(
            dataset_id=dataset_id,
            name=name,
            kind=kind,
            version=version,
            input_version=input_version,
            snapshot_reproducible=True,
            reproducibility_note=note,
        )
    if kind == "external":
        return SourceVersionRef(
            dataset_id=dataset_id,
            name=name,
            kind=kind,
            version=version,
            input_version=None,
            snapshot_reproducible=False,
            reproducibility_note="实时只读外部库表未保存历史快照，不可宣称重现历史数值",
        )
    if kind == "excel":
        return SourceVersionRef(
            dataset_id=None,
            name=name,
            kind=kind,
            version=None,
            input_version=None,
            snapshot_reproducible=False,
            reproducibility_note="临时本地表格零落盘输入，仅限本次运行，不保留历史快照",
        )
    return SourceVersionRef(
        dataset_id=dataset_id,
        name=name,
        kind=kind,
        version=version,
        input_version=None,
        snapshot_reproducible=False,
        reproducibility_note="实时组织视图未保存历史快照，随组织架构变更动态重算",
    )


def fallback_evidence_context(
    graph: PlanGraph,
    *,
    run_id: str,
    execution_mode: ExecutionMode,
) -> EvidenceContext:
    """无数据库会话的单测/纯引擎执行回退上下文，仅基于节点声明元数据构造来源引用。"""
    refs: dict[UUID, SourceVersionRef] = {}
    for node in graph.order:
        if isinstance(node, DatasetNode) and node.source_id not in refs:
            refs[node.source_id] = build_source_version_ref(
                dataset_id=node.config.dataset_id,
                name=node.label or f"数据集（{node.id}）",
                kind="external",
                version=None,
                input_version=None,
            )
        elif isinstance(node, ExcelNode) and node.source_id not in refs:
            refs[node.source_id] = build_source_version_ref(
                dataset_id=None,
                name=node.label or f"本地临时表格（{node.id}）",
                kind="excel",
                version=None,
                input_version=None,
            )
    return EvidenceContext(run_id=run_id, execution_mode=execution_mode, source_refs=refs)


def _format_column_list(columns: Sequence[str]) -> str:
    if not columns:
        return "（无）"
    head = "、".join(columns[:_MAX_COLUMN_PREVIEW])
    if len(columns) > _MAX_COLUMN_PREVIEW:
        return f"{head} 等共 {len(columns)} 列"
    return head


def _format_input_ports(edges: Sequence[Edge]) -> str:
    if not edges:
        return "无上游输入"
    parts = [f"{edge.target_port} ← {edge.source}:{edge.source_port}" for edge in edges]
    return "；".join(parts)


def trace_source_versions(
    graph: PlanGraph,
    node: Node,
    port: str,
    source_refs: Mapping[UUID, SourceVersionRef],
) -> list[SourceVersionRef]:
    """按拓扑顺序回溯本节点端口依赖的全部来源版本引用。"""
    port_state = graph.states.get((node.id, port))
    if port_state is not None:
        source_ids = set(port_state.sources)
    else:
        source_ids = set()
        visited: set[str] = set()
        stack = [node.id]
        nodes_by_id = {n.id: n for n in graph.order}
        while stack:
            current_id = stack.pop()
            if current_id in visited:
                continue
            visited.add(current_id)
            current_node = nodes_by_id.get(current_id)
            if isinstance(current_node, SourceNode):
                source_ids.add(current_node.source_id)
            stack.extend(edge.source for edge in graph.inputs.get(current_id, ()))

    ordered: list[SourceVersionRef] = []
    seen: set[UUID] = set()
    for candidate in graph.order:
        if not isinstance(candidate, SourceNode):
            continue
        src_id = candidate.source_id
        if src_id not in source_ids or src_id in seen:
            continue
        seen.add(src_id)
        ref = source_refs.get(src_id)
        if ref is not None:
            ordered.append(ref)
        elif isinstance(candidate, ExcelNode):
            ordered.append(
                build_source_version_ref(
                    dataset_id=None,
                    name=candidate.label or f"本地临时表格（{candidate.id}）",
                    kind="excel",
                    version=None,
                    input_version=None,
                )
            )
    return ordered


def summarize_node_logic(
    node: Node,
    *,
    port: str,
    incoming_edges: Sequence[Edge],
    output_columns: Sequence[str],
    source_versions: Sequence[SourceVersionRef],
) -> list[str]:
    """生成本节点口径、公式、条件或代码 SHA-256 摘要（严禁包含任何原始行值）。"""
    if isinstance(node, DatasetNode):
        summary: list[str] = []
        if source_versions:
            ref = source_versions[0]
            kind_label = _KIND_LABELS[ref.kind]
            summary.append(f"来源数据集：{ref.name}（{kind_label}）")
            if ref.input_version is not None:
                summary.append(f"输入版本：v{ref.input_version}")
        summary.append(f"输出列（{len(output_columns)}）：{_format_column_list(output_columns)}")
        return summary

    if isinstance(node, ExcelNode):
        return [
            "临时本地表格输入（服务端零落盘）",
            f"声明列（{len(node.config.columns)}）：{_format_column_list(list(node.config.columns))}",
        ]

    if isinstance(node, AggregateNode):
        groups_text = "、".join(node.config.groups) if node.config.groups else "全部汇总（无分组）"
        summary = [f"分组维度：{groups_text}"]
        for measure in node.config.measures:
            op_label = _AGG_OP_LABELS.get(measure.op, measure.op)
            expr = f"{measure.op}({measure.column})" if measure.column else f"{measure.op}(*)"
            summary.append(f"聚合口径：{measure.alias} = {expr}（{op_label}）")
        return summary

    if isinstance(node, FormulaNode):
        return [f"公式派生：{node.config.alias} = {node.config.expression}"]

    if isinstance(node, RatioNode):
        return [f"比值口径：{node.config.alias} = {node.config.numerator} / {node.config.denominator}"]

    if isinstance(node, SqlNode):
        origin = "AI 起草" if node.config.code_source == "ai_draft" else "用户编写"
        return [
            f"受限 SQL SHA-256：{digest(node.config.sql)}",
            f"代码来源：{origin}",
            f"输入端口：{_format_input_ports(incoming_edges)}",
            f"输出列：{_format_column_list(output_columns)}",
        ]

    if isinstance(node, PythonNode):
        origin = "AI 起草" if node.config.code_source == "ai_draft" else "用户编写"
        summary = [
            f"受限 Python SHA-256：{digest(node.config.code)}",
            f"代码来源：{origin}",
        ]
        if node.config.groups:
            summary.append(f"分组维度：{'、'.join(node.config.groups)}")
        summary.append(f"输入端口：{_format_input_ports(incoming_edges)}")
        summary.append(f"输出列：{_format_column_list(output_columns)}")
        return summary

    if isinstance(node, ChartNode):
        chart_label = _CHART_TYPE_LABELS.get(node.config.chart_type, node.config.chart_type)
        axis_label = node.config.axis if node.config.axis else "无（整体汇总）"
        summary = [
            f"图表类型：{chart_label}",
            f"分类轴：{axis_label}",
        ]
        if node.config.secondary_axis:
            summary.append(f"第二分类轴：{node.config.secondary_axis}")
        summary.append(f"展示度量：{'、'.join(node.config.measures)}")
        return summary

    if isinstance(node, OutputNode):
        display_label = _DISPLAY_LABELS.get(node.config.display, node.config.display)
        return [f"输出展示：{display_label}", f"输出列：{_format_column_list(output_columns)}"]

    if isinstance(node, FilterNode):
        op_label = _COMPARE_OP_LABELS.get(node.config.op, node.config.op)
        if node.config.op in {"in", "not_in"} and node.config.values:
            preview = "、".join(str(v) for v in node.config.values[:6])
            suffix = f" 等 {len(node.config.values)} 项" if len(node.config.values) > 6 else ""
            rhs = f"[{preview}{suffix}]"
        else:
            rhs = f"参数({node.config.parameter})" if node.config.parameter else str(node.config.value)
        return [f"筛选条件：{node.config.column} {op_label} {rhs}"]

    if isinstance(node, SplitNode):
        branch = "匹配分支" if port == "matched" else "未匹配分支"
        op_label = _COMPARE_OP_LABELS.get(node.config.op, node.config.op)
        if node.config.op in {"in", "not_in"} and node.config.values:
            preview = "、".join(str(v) for v in node.config.values[:6])
            suffix = f" 等 {len(node.config.values)} 项" if len(node.config.values) > 6 else ""
            rhs = f"[{preview}{suffix}]"
        else:
            rhs = f"参数({node.config.parameter})" if node.config.parameter else str(node.config.value)
        return [f"条件分流（{branch}）：{node.config.column} {op_label} {rhs}"]

    if isinstance(node, DeduplicateNode):
        direction = "降序" if node.config.descending else "升序"
        return [
            f"去重主键：{'、'.join(node.config.keys)}",
            f"保留策略：按 {node.config.order_by} {direction}保留首行",
        ]

    if isinstance(node, UniqueNode):
        return [f"唯一性校验主键：{'、'.join(node.config.keys)}"]

    if isinstance(node, TrimNode):
        side_label = _TRIM_SIDE_LABELS.get(node.config.side, node.config.side)
        return [f"去除空白：列 {node.config.column}（{side_label}）"]

    if isinstance(node, ConvertNode):
        target_label = _CONVERT_TARGET_LABELS.get(node.config.target, node.config.target)
        return [f"类型转换：列 {node.config.column} → {target_label}"]

    if isinstance(node, MissingNode):
        action_label = _MISSING_ACTION_LABELS.get(node.config.action, node.config.action)
        return [f"缺失值处理：列 {node.config.column}（{action_label}）"]

    if isinstance(node, CleanNode):
        cfg = node.config
        action_label = _CLEAN_ACTION_LABELS.get(cfg.action, cfg.action)
        if cfg.action == "outlier_flag":
            method_label = "Z-Score" if cfg.method == "zscore" else "IQR"
            mode_label = "标记并过滤异常行" if cfg.filter_outliers else "仅标记异常列（保留原行）"
            target_col = cfg.output_column or f"{cfg.column}_is_outlier"
            return [f"高级清洗（{action_label} · {method_label}）：列 {cfg.column} → {target_col}（{mode_label}）"]
        default_target = cfg.column if cfg.action == "regex_replace" else f"{cfg.column}_extracted"
        target_col = cfg.output_column or default_target
        return [f"高级清洗（{action_label}）：列 {cfg.column} → {target_col}"]

    if isinstance(node, StandardizeNode):
        cfg = node.config
        target_col = cfg.output_column or cfg.column
        kinds = "、".join(dict.fromkeys(_RULE_KIND_LABELS.get(r.kind, r.kind) for r in cfg.rules))
        summary = [f"业务标准化：列 {cfg.column} → {target_col}（共 {len(cfg.rules)} 条规则：{kinds}）"]
        if cfg.rule_set_id is not None:
            name_part = f"{cfg.rule_set_name} · " if cfg.rule_set_name else ""
            ver_part = f"v{cfg.rule_version}" if cfg.rule_version is not None else "未锁定版本"
            summary.append(f"规则集引用：{name_part}rule_set_id={cfg.rule_set_id}（{ver_part}）")
        elif cfg.rule_set_name:
            summary.append(f"规则集名称：{cfg.rule_set_name}")
        if cfg.include_confidence:
            summary.append(f"附带复核列：{target_col}_confidence、{target_col}_candidates")
        return summary

    if isinstance(node, WindowStatsNode):
        cfg = node.config
        metric_label = METRIC_LABELS.get(cfg.metric, cfg.metric)
        summary = [f"窗口与统计分析（{metric_label}）：主列 {cfg.value_column}"]
        if cfg.secondary_column:
            summary.append(f"第二数值列：{cfg.secondary_column}")
        if cfg.partition_by:
            summary.append(f"分区维度：{'、'.join(cfg.partition_by)}")
        if cfg.order_by:
            summary.append(f"排序列：{cfg.order_by}")
        if cfg.metric == "coverage":
            denom_desc = (
                f"分母列 {cfg.denominator_column}"
                if cfg.denominator_column
                else f"目标全集分母 {cfg.target_denominator:g}"
                if cfg.target_denominator is not None
                else "未配置"
            )
            summary.append(f"覆盖率分母：{denom_desc}")
        return summary

    if isinstance(node, CohortRetentionNode):
        cfg = node.config
        seg_part = f"，分组 {_format_column_list(cfg.segment_by)}" if cfg.segment_by else ""
        return [
            f"留存队列分析（粒度 {cfg.granularity}，最多 {cfg.max_periods} 期）："
            f"主体 {cfg.entity_column}，周期 {cfg.period_column}{seg_part}"
        ]

    if isinstance(node, HypothesisTestNode):
        cfg = node.config
        if cfg.test_kind == "paired_t":
            return [f"假设检验（配对 t 检验，α={cfg.alpha:g}）：{cfg.value_column} vs {cfg.second_value_column}"]
        if cfg.test_kind == "chi_square":
            return [f"假设检验（卡方独立性检验，α={cfg.alpha:g}）：{cfg.group_column} × {cfg.target_column}"]
        kind_lbl = "Welch t 检验" if cfg.test_kind == "welch_t" else "Student t 检验"
        return [f"假设检验（双样本 {kind_lbl}，α={cfg.alpha:g}）：{cfg.value_column} 按 {cfg.group_column} 分组对比"]

    if isinstance(node, AnovaTestNode):
        cfg = node.config
        return [f"单因素方差分析（ANOVA，α={cfg.alpha:g}）：{cfg.value_column} ~ {cfg.group_column}"]

    if isinstance(node, WeightedStatsNode):
        cfg = node.config
        grp_part = f"，分组 {_format_column_list(cfg.group_by)}" if cfg.group_by else "（全表）"
        return [
            f"抽样加权统计（置信水平 {cfg.confidence_level * 100:.1f}%）："
            f"值列 {cfg.value_column}，权重列 {cfg.weight_column}{grp_part}"
        ]

    if isinstance(node, CrosstabAnalysisNode):
        cfg = node.config
        mode_lbl = f"多选（分隔符 {cfg.multi_select_delimiter}）" if cfg.multi_select_delimiter else "单选"
        weight_part = f"，加权列 {cfg.weight_column}" if cfg.weight_column else ""
        return [f"问卷交叉分析（{mode_lbl}）：{cfg.row_column} × {cfg.col_column}{weight_part}"]

    if isinstance(node, DropEmptyNode):
        cfg = node.config
        scope_map = {"both": "空行与空列", "rows_only": "仅空行", "columns_only": "仅空列"}
        keep_part = f"，强制保留 {_format_column_list(cfg.keep_columns)}" if cfg.keep_columns else ""
        return [
            f"一键清理空行列（{scope_map.get(cfg.scope, cfg.scope)}，"
            f"列空值阈值 {cfg.column_null_threshold:.0%}）{keep_part}"
        ]

    if isinstance(node, SplitMergeColumnsNode):
        cfg = node.config
        if cfg.mode == "split":
            targets = cfg.resolved_split_targets()
            how_txt = f"正则 {cfg.regex_pattern}" if cfg.split_by == "regex" else f"分隔符 {cfg.delimiter!r}"
            return [f"多列拆分：{cfg.source_column} 按 {how_txt} 拆分为 {_format_column_list(targets)}"]
        return [
            f"多列合并：{_format_column_list(cfg.source_columns)} 以 {cfg.merge_separator!r} 合并为 {cfg.output_column}"
        ]

    if isinstance(node, MlClusterNode):
        cfg = node.config
        return [
            f"可控聚类分析（K-Means++，k={cfg.k}，seed={cfg.seed}）：特征列 {_format_column_list(cfg.feature_columns)}",
            f"输出聚类编号列 {cfg.output_column}（标准化：{'是' if cfg.standardize else '否'}）",
        ]

    if isinstance(node, MlSupervisedNode):
        cfg = node.config
        kind_label = "线性/岭回归" if cfg.task_kind == "regression" else "L2 逻辑回归二分类"
        feat_str = _format_column_list(cfg.feature_columns)
        return [
            f"受控建模（{kind_label}，seed={cfg.seed}）：目标 {cfg.target_column} ~ {feat_str}",
            f"留出集比例 {cfg.test_ratio:.0%}，L2 正则化 {cfg.regularization:g}，预测列 {cfg.prediction_column}",
        ]

    if isinstance(node, AnomalyDetectNode):
        cfg = node.config
        grp_part = f"，分组维度 {_format_column_list(cfg.group_by)}" if cfg.group_by else "（全局）"
        return [
            f"异常检测（{cfg.method}，阈值 {cfg.threshold:g}）：列 {cfg.value_column}{grp_part}",
            f"输出分值列 {cfg.output_score_column}、标记列 {cfg.output_flag_column}",
        ]

    if isinstance(node, TsForecastNode):
        cfg = node.config
        grp_part = f"，分组维度 {_format_column_list(cfg.group_by)}" if cfg.group_by else ""
        return [
            f"时间序列预测（{cfg.method}，未来 {cfg.horizon} 期）："
            f"时间列 {cfg.time_column}，数值列 {cfg.value_column}{grp_part}",
            f"预测置信区间 {cfg.confidence_level * 100:.1f}%",
        ]

    if isinstance(node, AssociationRulesNode):
        cfg = node.config
        return [
            f"关联规则挖掘（Apriori）：事务列 {cfg.transaction_column}，项列 {cfg.item_column}",
            f"阈值：支持度 ≥ {cfg.min_support:g}，置信度 ≥ {cfg.min_confidence:g}，提升度 ≥ {cfg.min_lift:g}",
        ]

    if isinstance(node, SubflowNode):
        cfg = node.config
        expanded = summarize_subflow_steps(node)
        summary = [
            f"子流程引用：{cfg.subflow_name}（subflow_id={cfg.subflow_id} · v{cfg.subflow_version}）",
            f"展开步骤摘要（共 {len(expanded)} 步）：{' → '.join(expanded)}",
        ]
        if cfg.input_column_map:
            mapped = [f"{src}→{dst}" for src, dst in cfg.input_column_map.items()]
            summary.append(f"输入列映射：{_format_column_list(mapped)}")
        if cfg.parameter_values:
            summary.append(f"绑定参数名：{', '.join(sorted(cfg.parameter_values))}")
        return summary

    if isinstance(node, SelectNode):
        mapped = [f"{src}→{dst}" if src != dst else src for src, dst in node.config.columns.items()]
        return [f"选列与改名（{len(mapped)} 列）：{_format_column_list(mapped)}"]

    if isinstance(node, SortNode):
        direction = "降序" if node.config.descending else "升序"
        return [f"排序：按 {node.config.column} {direction}"]

    if isinstance(node, JoinNode):
        cfg = node.config
        how_label = _JOIN_HOW_LABELS.get(cfg.how, cfg.how)
        pairs = cfg.resolved_key_pairs()
        mode_map = {"exact": "精确等值", "fuzzy": "模糊相似度", "asof": "时间区间 As-Of"}
        mode_label = mode_map.get(cfg.match_mode, cfg.match_mode)
        pair_desc = " 且 ".join(f"{lk} = {rk}" for lk, rk in pairs)
        extra_notes: list[str] = []
        if cfg.match_mode == "fuzzy":
            extra_notes.append(
                f"算法 {cfg.fuzzy_algorithm}，阈值 ≥ {cfg.fuzzy_threshold:.2f}，置信度列 {cfg.confidence_column}"
            )
        elif cfg.match_mode == "asof":
            tol_desc = (
                f"容差 {cfg.asof_tolerance_value}{cfg.asof_tolerance_unit}"
                if cfg.asof_tolerance_value is not None
                else "不限容差"
            )
            extra_notes.append(f"方向 {cfg.asof_strategy}，{tol_desc}")
        if cfg.allow_many_to_many:
            extra_notes.append(
                f"多对多防爆上限 {cfg.max_output_rows}" if cfg.max_output_rows is not None else "多对多预估防爆模式"
            )
        suffix = f"（{'；'.join(extra_notes)}）" if extra_notes else ""
        return [f"关联（{how_label} · {mode_label}）：{pair_desc}{suffix}"]

    if isinstance(node, UnionNode):
        return [f"追加合并：按顺序合并 {len(incoming_edges)} 个输入端口"]

    if isinstance(node, LookupNode):
        return [f"受控查维：左键 {node.config.left_key} → 右键 {node.config.right_key}"]

    if isinstance(node, OrgMatchNode):
        conflict_label = "标为待核对" if node.config.on_conflict == "mark_pending" else "阻断报错"
        if node.config.mode == "employee_no":
            extra = "（附带当前主部门，非历史归属）" if node.config.include_primary_department else ""
            return [
                f"经办工号左关联：左键 {node.config.left_key}{extra}",
                f"冲突策略：{conflict_label} · 输出前缀 {node.config.output_prefix}",
            ]
        return [
            f"授权部门左关联：左键 {node.config.left_key}（依据 {node.config.department_match_by}）",
            f"冲突策略：{conflict_label} · 输出前缀 {node.config.output_prefix}",
        ]

    return [f"节点计算：{node.info.label}（{node.type}）"]


def _collect_input_counts(
    node: Node,
    incoming_edges: Sequence[Edge],
    upstream_counts: Mapping[Address, int],
    source_full_counts: Mapping[UUID, int],
) -> tuple[dict[str, int], int | None]:
    """汇总本节点各上游输入端口行数，并计算基准对比行数。"""
    if isinstance(node, SourceNode):
        full_count = source_full_counts.get(node.source_id)
        if full_count is not None:
            return {"source": full_count}, full_count
        return {}, None

    port_totals = Counter(edge.target_port for edge in incoming_edges)
    counts: dict[str, int] = {}
    for edge in incoming_edges:
        upstream = upstream_counts.get((edge.source, edge.source_port))
        if upstream is None:
            continue
        key = f"{edge.target_port}[{edge.ordinal}]" if port_totals[edge.target_port] > 1 else edge.target_port
        counts[key] = upstream

    if not counts:
        return {}, None
    if len(incoming_edges) == 1 and len(counts) == 1:
        return counts, next(iter(counts.values()))
    if isinstance(node, UnionNode) and len(counts) == len(incoming_edges):
        return counts, sum(counts.values())
    if isinstance(node, JoinNode) and "left" in counts:
        return counts, counts["left"]
    return counts, None


def build_node_evidence(
    *,
    graph: PlanGraph,
    node: Node,
    port: str,
    state: State,
    output_columns: Sequence[str],
    display_row_count: int,
    limits: Limits,
    upstream_counts: Mapping[Address, int],
    context: EvidenceContext,
) -> NodeEvidence:
    """构造单节点端口的结构化计算依据（纯函数、无副作用、不落原始业务行）。"""
    incoming_edges = graph.inputs.get(node.id, ())
    source_versions = trace_source_versions(graph, node, port, context.source_refs)
    rule_versions = trace_rule_versions(graph, node, context.rule_versions, port=port)
    summary = summarize_node_logic(
        node,
        port=port,
        incoming_edges=incoming_edges,
        output_columns=output_columns,
        source_versions=source_versions,
    )
    display_limit = min(_DETAIL_DISPLAY_LIMIT, limits.max_rows)
    person_detail = state.view.person_key is not None
    suppressed = state.hidden and context.execution_mode != "schema_only"

    if context.execution_mode == "schema_only":
        return NodeEvidence(
            run_id=context.run_id,
            node_id=node.id,
            node_type=node.type,
            execution_mode="schema_only",
            is_sample=False,
            sample_limitation=None,
            input_row_counts={},
            output_row_count=0,
            row_delta=None,
            truncated=False,
            source_versions=source_versions,
            formula_or_metric_summary=summary,
            plan_digest=context.plan_digest,
            canvas_version=context.canvas_version,
            rule_versions=rule_versions,
        )

    if person_detail or suppressed:
        # 涉人明细或小样本隐藏结果绝不泄露输入/输出真实行数。
        if context.execution_mode == "sample_preview":
            limitation = (
                "候选样本预览：小样本保护已隐藏分组结果，不展示行数或明细，不可作为全量结论"
                if suppressed
                else "候选样本预览：涉人明细仅返回列结构，不返回原始行，不可作为全量结论"
            )
            return NodeEvidence(
                run_id=context.run_id,
                node_id=node.id,
                node_type=node.type,
                execution_mode="sample_preview",
                is_sample=True,
                sample_limitation=limitation,
                input_row_counts={},
                output_row_count=0,
                row_delta=None,
                truncated=False,
                source_versions=source_versions,
                formula_or_metric_summary=summary,
                plan_digest=context.plan_digest,
                canvas_version=context.canvas_version,
                rule_versions=rule_versions,
            )
        effective_mode: ExecutionMode = "schema_only" if person_detail else "full"
        return NodeEvidence(
            run_id=context.run_id,
            node_id=node.id,
            node_type=node.type,
            execution_mode=effective_mode,
            is_sample=False,
            sample_limitation=None,
            input_row_counts={},
            output_row_count=0,
            row_delta=None,
            truncated=False,
            source_versions=source_versions,
            formula_or_metric_summary=summary,
            plan_digest=context.plan_digest,
            canvas_version=context.canvas_version,
            rule_versions=rule_versions,
        )

    if state.notes:
        summary.extend(state.notes)

    output_row_count = state.row_count if state.row_count is not None else display_row_count
    display_truncated = output_row_count > display_row_count
    input_counts, baseline = _collect_input_counts(node, incoming_edges, upstream_counts, context.source_full_counts)
    row_delta = output_row_count - baseline if baseline is not None else None
    source_sampled = (
        isinstance(node, SourceNode)
        and context.sample_size is not None
        and baseline is not None
        and baseline > output_row_count
    )
    truncated = display_truncated or source_sampled

    if context.execution_mode == "sample_preview":
        if context.sample_size is not None:
            limitation = (
                f"样本预览模式：输入仅截取前 {context.sample_size} 行"
                f"（明细展示上限 {display_limit} 行），仅用于核对结构与逻辑，不可作为全量结论"
            )
        elif display_truncated:
            limitation = (
                f"样本预览模式：底层计算共 {output_row_count} 行，当前仅展示前 {display_row_count} 行"
                f"（展示上限 {display_limit} 行），尚未正式保存，不可作为全量结论"
            )
        else:
            limitation = (
                f"样本预览模式（明细展示上限 {display_limit} 行）："
                "候选预览尚未正式保存，请以正式运行的全量计算结果为准，不可作为全量结论"
            )
        return NodeEvidence(
            run_id=context.run_id,
            node_id=node.id,
            node_type=node.type,
            execution_mode="sample_preview",
            is_sample=True,
            sample_limitation=limitation,
            input_row_counts=input_counts,
            output_row_count=output_row_count,
            row_delta=row_delta,
            truncated=truncated,
            source_versions=source_versions,
            formula_or_metric_summary=summary,
            plan_digest=context.plan_digest,
            canvas_version=context.canvas_version,
            rule_versions=rule_versions,
        )

    is_sample = display_truncated
    limitation = (
        f"全量计算共 {output_row_count} 行，当前界面仅返回前 {display_row_count} 行展示样本"
        f"（展示上限 {display_limit} 行），不可仅凭截断展示行作全量结论"
        if display_truncated
        else None
    )
    return NodeEvidence(
        run_id=context.run_id,
        node_id=node.id,
        node_type=node.type,
        execution_mode="full",
        is_sample=is_sample,
        sample_limitation=limitation,
        input_row_counts=input_counts,
        output_row_count=output_row_count,
        row_delta=row_delta,
        truncated=display_truncated,
        source_versions=source_versions,
        formula_or_metric_summary=summary,
        plan_digest=context.plan_digest,
        canvas_version=context.canvas_version,
        rule_versions=rule_versions,
    )
