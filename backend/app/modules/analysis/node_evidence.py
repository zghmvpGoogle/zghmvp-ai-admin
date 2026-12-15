"""纯函数式节点结构化计算依据构造器（严格不含任何业务原始行数据，不单独注册 AI 工具）。"""

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from uuid import UUID

from app.engine.analytics.graph import Address, PlanGraph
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
    UnionNode,
)
from app.engine.analytics.plan import Edge, State, digest
from app.engine.analytics.processing import (
    ConvertNode,
    DeduplicateNode,
    MissingNode,
    TrimNode,
    UniqueNode,
)
from app.engine.analytics.sandbox import Limits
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
}

_CHART_TYPE_LABELS: dict[str, str] = {
    "bar": "柱状图",
    "line": "折线图",
    "pie": "饼图",
    "table": "表格",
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
        return [
            f"图表类型：{chart_label}",
            f"分类轴：{axis_label}",
            f"展示度量：{'、'.join(node.config.measures)}",
        ]

    if isinstance(node, OutputNode):
        display_label = _DISPLAY_LABELS.get(node.config.display, node.config.display)
        return [f"输出展示：{display_label}", f"输出列：{_format_column_list(output_columns)}"]

    if isinstance(node, FilterNode):
        op_label = _COMPARE_OP_LABELS.get(node.config.op, node.config.op)
        rhs = f"参数({node.config.parameter})" if node.config.parameter else str(node.config.value)
        return [f"筛选条件：{node.config.column} {op_label} {rhs}"]

    if isinstance(node, SplitNode):
        branch = "匹配分支" if port == "matched" else "未匹配分支"
        op_label = _COMPARE_OP_LABELS.get(node.config.op, node.config.op)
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

    if isinstance(node, SelectNode):
        mapped = [f"{src}→{dst}" if src != dst else src for src, dst in node.config.columns.items()]
        return [f"选列与改名（{len(mapped)} 列）：{_format_column_list(mapped)}"]

    if isinstance(node, SortNode):
        direction = "降序" if node.config.descending else "升序"
        return [f"排序：按 {node.config.column} {direction}"]

    if isinstance(node, JoinNode):
        how_label = "左连接" if node.config.how == "left" else "内连接"
        return [f"关联（{how_label}）：左键 {node.config.left_key} = 右键 {node.config.right_key}"]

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
        )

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
    )
