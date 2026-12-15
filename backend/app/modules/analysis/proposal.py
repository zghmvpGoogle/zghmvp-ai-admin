"""将本轮代号解析为受检操作。全程在副本上计算，不执行图或写入画布。"""

import ast
import json
import re
import secrets
from dataclasses import dataclass, field
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel

from app.ai.analysis import AssistantInput, ClarificationPrompt
from app.ai.proposal import (
    Chart,
    Condition,
    Configure,
    Connect,
    Disconnect,
    DraftCode,
    Join,
    Lookup,
    Output,
    ProposalBatch,
    Ratio,
    Remove,
    Select,
    Sort,
    Source,
    Summary,
    Union,
)
from app.engine.analytics.combine import check_lookup_key
from app.engine.analytics.formula import expression
from app.engine.analytics.nodes import AggregateConfig, PythonNode, SqlNode, registry
from app.engine.analytics.plan import Edge, Parameter, Plan, Position, digest
from app.engine.analytics.python_sandbox import expressions
from app.engine.analytics.registry import Strict
from app.engine.analytics.sandbox import DEPARTMENT_NAME
from app.modules.analysis.model_access import SourceAccessInput, SourceKind
from app.modules.analysis.schemas import Classification, DraftNode, DraftPlan, FieldBindingItem, ProposalBase


class Change(Strict):
    kind: Literal["node", "edge"]
    before: DraftNode | Edge | None
    after: DraftNode | Edge | None


@dataclass(frozen=True)
class ColumnBinding:
    """单个可见字段在当前提案上下文中的完整来源与稳定标识绑定。"""

    code: str
    short_code: str | None
    source_node_id: str | None
    dataset_id: UUID | None
    source_kind: SourceKind
    port: str
    field_id: str
    column: str
    label: str
    role: Classification


@dataclass(frozen=True)
class Vocabulary:
    columns: dict[str, str]
    parameters: dict[str, str]
    protected: bool
    department_ref: str | None = None
    primary_protected: bool | None = None
    bindings: dict[str, ColumnBinding] = field(default_factory=dict)
    primary_source_nodes: tuple[str, ...] = ()
    source_versions: dict[str, int] = field(default_factory=dict)
    source_access_inputs: tuple[SourceAccessInput, ...] = ()


def fingerprint(value: object) -> str:
    return digest(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False))


def base_digest(base: ProposalBase) -> str:
    # 锚点仅用于生成时限定分支，归一化后的操作已绑定实际节点和端口。
    return fingerprint(base.model_dump(mode="json", exclude={"anchor", "anchor_port"}))


def candidate_digest(plan: Plan, parameters: list[Parameter]) -> str:
    return fingerprint([plan.model_dump(mode="json"), [p.model_dump() for p in parameters]])


def _id() -> str:
    # 仅用字母，避免把内部编号识别为长数字个人信息。
    return "ai_" + secrets.token_hex(16).translate(str.maketrans("0123456789", "ghijklmnop"))


def _configure(op: Configure, base: ProposalBase, vocabulary: Vocabulary, identifier: str) -> DraftNode:
    spec = next(s for s in registry.specs(manage=True, author=False) if s.type == op.config.type)
    if not spec.can_add:
        raise ValueError("节点不可用")
    columns = vocabulary.columns
    config: dict[str, Any]
    match op.config:
        case Source():
            if base.dataset_id is None:
                raise ValueError("纯文件画布不能引入后台数据集")
            if base.draft.definition.nodes:
                raise ValueError("不能替换数据集")
            config = {"dataset_id": base.dataset_id}
        case Join() | Lookup():
            config = {"left_key": columns[op.config.left_key], "right_key": columns[op.config.right_key]}
            if isinstance(op.config, Join):
                config["how"] = op.config.how
            else:
                check_lookup_key(config["left_key"])
        case Union():
            config = {}
        case Summary(groups=groups, operation=operation, column=column, display=display):
            config = {
                "groups": [columns[g] for g in groups],
                "display": display,
                "measures": [{"op": operation, "column": columns[column] if column else None, "alias": "total"}],
            }
        case Chart(chart_type=chart, axis=axis, measures=measures):
            config = {
                "chart_type": chart,
                "axis": columns[axis] if axis else None,
                "measures": [columns[m] for m in measures],
            }
        case Output(display=display):
            config = {"display": display}
        case Sort(column=field, descending=descending):
            # 已有汇总的首列别名由本地配置解析，不能假设等于新提案的默认别名 total。
            anchor = next((n for n in base.draft.definition.nodes if n.id == base.anchor), None)
            column = (
                AggregateConfig.model_validate(anchor.config).measures[0].alias
                if field == "M1" and anchor and anchor.type == "aggregate"
                else columns[field]
            )
            config = {"column": column, "descending": descending}
        case Select(columns=selected):
            config = {"columns": {columns[k]: columns[k] for k in selected}}
        case Ratio(numerator=a, denominator=b):
            config = {"numerator": columns[a], "denominator": columns[b], "alias": "ratio"}
        case Condition(column=field, op=comparison, parameter=param):
            config = {"column": columns[field], "op": comparison, "parameter": vocabulary.parameters[param]}
    parsed = registry.parse(spec.type, identifier, spec.config_version, config)
    return DraftNode.model_validate(parsed.model_dump(mode="json"))


def _check_department_proposal(
    base: ProposalBase,
    batch: ProposalBatch,
    vocabulary: Vocabulary,
    refs: dict[str, str],
    cut_edges: set[str],
    removed_nodes: set[str],
    *,
    intent: str,
) -> None:
    if not vocabulary.department_ref:
        raise ValueError("当前数据集没有可确认的部门维度")
    allowed_refs = {vocabulary.department_ref, f"D1.{vocabulary.department_ref}"}
    primary_protected = vocabulary.protected if vocabulary.primary_protected is None else vocabulary.primary_protected
    expected_op = "distinct_person" if primary_protected else "count"
    primary_sources = {
        n.id
        for n in base.draft.definition.nodes
        if n.type == "dataset" and str(n.config.get("dataset_id")) == str(base.dataset_id)
    }
    aggregates: set[str] = set()
    charts: set[str] = set()
    for op in batch.operations:
        if not isinstance(op, Configure):
            continue
        if isinstance(op.config, Source):
            primary_sources.add(refs[op.node])
        elif isinstance(op.config, Summary):
            if (
                len(op.config.groups) != 1
                or op.config.groups[0] not in allowed_refs
                or op.config.operation != expected_op
                or op.config.column is not None
            ):
                raise ValueError("按部门汇总只能使用主来源已确认的部门维度与对应统计方式")
            aggregates.add(refs[op.node])
        elif isinstance(op.config, Chart):
            if intent == "bar" and (op.config.chart_type != "bar" or op.config.axis not in allowed_refs):
                raise ValueError("按部门柱状图横轴必须使用主来源已确认的部门维度")
            charts.add(refs[op.node])
    if not aggregates or (intent == "bar" and not charts):
        raise ValueError("缺少按部门汇总或柱状图节点")
    incoming_sources: dict[str, set[str]] = {node_id: set() for node_id in aggregates | charts}
    for edge in base.draft.definition.edges:
        if edge.id in cut_edges or edge.source in removed_nodes or edge.target in removed_nodes:
            continue
        if edge.target in incoming_sources:
            incoming_sources[edge.target].add(edge.source)
    for op in batch.operations:
        if isinstance(op, Connect):
            target = refs[op.target]
            if target in incoming_sources:
                incoming_sources[target].add(refs[op.source])
    if any(
        not incoming_sources[node_id] or not incoming_sources[node_id].issubset(primary_sources)
        for node_id in aggregates
    ):
        raise ValueError("按部门汇总必须连接当前主来源数据集")
    if intent == "bar" and any(
        not incoming_sources[node_id] or not incoming_sources[node_id].issubset(aggregates) for node_id in charts
    ):
        raise ValueError("按部门柱状图必须连接本次部门汇总节点")


def _primary_source_nodes(base: ProposalBase, vocabulary: Vocabulary) -> set[str]:
    if vocabulary.primary_source_nodes:
        return set(vocabulary.primary_source_nodes)
    if base.dataset_id is None:
        if base.source_node_id:
            return {base.source_node_id}
        excel_ids = [n.id for n in base.draft.definition.nodes if n.type == "excel" and bool(n.config.get("columns"))]
        return {excel_ids[0]} if excel_ids else set()
    return {
        n.id
        for n in base.draft.definition.nodes
        if n.type == "dataset" and str(n.config.get("dataset_id")) == str(base.dataset_id)
    }


def _check_field_bound_proposal(
    base: ProposalBase,
    batch: ProposalBatch,
    vocabulary: Vocabulary,
    refs: dict[str, str],
    cut_edges: set[str],
    removed_nodes: set[str],
    *,
    intent: str,
    target_group_ref: str | None,
    target_measure_ref: str | None,
    target_operation: str | None,
) -> None:
    if not target_group_ref or not target_operation:
        raise ValueError("缺少已确认的业务分组维度与统计方式")
    allowed_group_refs = {target_group_ref, f"D1.{target_group_ref}"}
    allowed_measure_refs = (
        {target_measure_ref, f"D1.{target_measure_ref}"} if target_measure_ref is not None else {None}
    )
    primary_sources = _primary_source_nodes(base, vocabulary)
    aggregates: set[str] = set()
    charts: set[str] = set()
    for op in batch.operations:
        if not isinstance(op, Configure):
            continue
        if isinstance(op.config, Source):
            if base.dataset_id is None:
                raise ValueError("纯文件画布不能引入后台数据集")
            primary_sources.add(refs[op.node])
        elif isinstance(op.config, Summary):
            if (
                len(op.config.groups) != 1
                or op.config.groups[0] not in allowed_group_refs
                or op.config.operation != target_operation
                or op.config.column not in allowed_measure_refs
            ):
                raise ValueError("业务维度汇总必须严格绑定已确认的字段与统计方式，禁止猜测其他字段")
            aggregates.add(refs[op.node])
        elif isinstance(op.config, Chart):
            if intent == "field_bar" and (op.config.chart_type != "bar" or op.config.axis not in allowed_group_refs):
                raise ValueError("柱状图横轴必须绑定已确认的业务维度")
            charts.add(refs[op.node])
    if not aggregates or (intent == "field_bar" and not charts):
        raise ValueError("缺少按业务维度汇总或柱状图节点")
    incoming_sources: dict[str, set[str]] = {node_id: set() for node_id in aggregates | charts}
    for edge in base.draft.definition.edges:
        if edge.id in cut_edges or edge.source in removed_nodes or edge.target in removed_nodes:
            continue
        if edge.target in incoming_sources:
            incoming_sources[edge.target].add(edge.source)
    for op in batch.operations:
        if isinstance(op, Connect):
            target = refs[op.target]
            if target in incoming_sources:
                incoming_sources[target].add(refs[op.source])
    if any(
        not incoming_sources[node_id] or not incoming_sources[node_id].issubset(primary_sources)
        for node_id in aggregates
    ):
        raise ValueError("业务维度汇总必须连接当前画布主来源节点")
    if intent == "field_bar" and any(
        not incoming_sources[node_id] or not incoming_sources[node_id].issubset(aggregates) for node_id in charts
    ):
        raise ValueError("柱状图必须连接本次新增的业务维度汇总节点")


def resolve_requested_field_bindings(
    vocabulary: Vocabulary,
    *,
    group_field: str,
    measure_field: str | None,
    operation: Literal["count", "sum", "avg"],
) -> tuple[str | None, str | None, ClarificationPrompt | None]:
    """在当前主来源可见字段白名单内精确解析业务维度与度量（禁止猜首维或暴露隐藏列）。"""
    primary_bindings: list[ColumnBinding] = []
    seen_primary: set[tuple[str | None, UUID | None, str]] = set()
    for binding in vocabulary.bindings.values():
        if binding.short_code is None:
            continue
        dedupe_key = (binding.source_node_id, binding.dataset_id, binding.column)
        if dedupe_key in seen_primary:
            continue
        seen_primary.add(dedupe_key)
        primary_bindings.append(binding)
    target_dim_key = group_field.strip().lower()

    def _match_candidates(query_key: str, role: Classification) -> list[ColumnBinding]:
        matched: list[ColumnBinding] = []
        seen_cols: set[str] = set()
        for item in primary_bindings:
            if item.role != role:
                continue
            aliases = {item.column.lower(), item.field_id.lower(), item.label.lower()}
            if query_key in aliases and item.column not in seen_cols:
                matched.append(item)
                seen_cols.add(item.column)
        return matched

    dim_matches = _match_candidates(target_dim_key, "dimension")
    if not dim_matches:
        available_dims = [
            b.label if b.label == b.column else f"{b.label}({b.column})"
            for b in primary_bindings
            if b.role == "dimension"
        ]
        dim_hint = "、".join(available_dims[:10]) if available_dims else "暂无可用维度"
        return (
            None,
            None,
            ClarificationPrompt(
                reason_code="unresolved_field",
                missing_items=(f"维度字段「{group_field}」",),
                questions=(
                    f"当前已授权输入中未找到可用的维度字段「{group_field}」（可能是字段不存在、无查看权限或属于度量列，系统禁止自动替换为首个维度）。",
                    f"请从当前可见维度中选择具体字段：{dim_hint}。",
                ),
            ),
        )
    if len(dim_matches) > 1:
        options = "、".join(f"{b.label}({b.field_id})" for b in dim_matches)
        return (
            None,
            None,
            ClarificationPrompt(
                reason_code="ambiguous_field",
                missing_items=(f"存在重名歧义的维度「{group_field}」",),
                questions=(f"维度「{group_field}」匹配到多个可见字段（{options}），请使用明确的字段标识指定。",),
            ),
        )
    group_ref = dim_matches[0].short_code
    assert group_ref is not None

    if operation == "count" or measure_field is None:
        return group_ref, None, None

    measure_matches = _match_candidates(measure_field.strip().lower(), "measure")
    if not measure_matches:
        available_measures = [
            b.label if b.label == b.column else f"{b.label}({b.column})"
            for b in primary_bindings
            if b.role == "measure"
        ]
        measure_hint = "、".join(available_measures[:10]) if available_measures else "暂无可用数值度量（可改用计数）"
        return (
            None,
            None,
            ClarificationPrompt(
                reason_code="unresolved_field",
                missing_items=(f"度量字段「{measure_field}」",),
                questions=(
                    f"当前已授权输入中未找到可用于数值汇总的度量字段「{measure_field}」（隐藏或脱敏列不可用于求平均/合计）。",
                    f"请从当前可见度量中选择具体字段：{measure_hint}。",
                ),
            ),
        )
    if len(measure_matches) > 1:
        options = "、".join(f"{b.label}({b.field_id})" for b in measure_matches)
        return (
            None,
            None,
            ClarificationPrompt(
                reason_code="ambiguous_field",
                missing_items=(f"存在重名歧义的度量「{measure_field}」",),
                questions=(f"度量「{measure_field}」匹配到多个可见字段（{options}），请使用明确的字段标识指定。",),
            ),
        )
    return group_ref, measure_matches[0].short_code, None


def extract_field_bindings(changes: list[Change], vocabulary: Vocabulary) -> list[FieldBindingItem]:
    """从已校验的提案改动中提取显式字段绑定清单，用于提案核查与前端展示。"""
    by_column: dict[str, ColumnBinding] = {}
    for binding in vocabulary.bindings.values():
        # 主来源优先保留
        if binding.column not in by_column or binding.short_code is not None:
            by_column[binding.column] = binding

    results: list[FieldBindingItem] = []
    seen: set[tuple[str | None, UUID | None, str, str]] = set()

    def _append(
        col_name: str | None,
        usage: Literal["group_by", "measure", "axis", "join_key", "filter", "sort", "select", "code_input"],
    ) -> None:
        if not col_name:
            return
        binding = by_column.get(col_name)
        if binding is None:
            return
        key = (binding.source_node_id, binding.dataset_id, binding.field_id, usage)
        if key in seen:
            return
        seen.add(key)
        results.append(
            FieldBindingItem(
                source_node_id=binding.source_node_id,
                dataset_id=binding.dataset_id,
                source_kind=binding.source_kind,
                port=binding.port,
                field_id=binding.field_id,
                column=binding.column,
                label=binding.label,
                role=binding.role,
                usage=usage,
            )
        )

    for change in changes:
        node = change.after
        if not isinstance(node, DraftNode):
            continue
        cfg = node.config
        if node.type == "aggregate":
            for grp in cfg.get("groups") or []:
                if isinstance(grp, str):
                    _append(grp, "group_by")
            for measure in cfg.get("measures") or []:
                if isinstance(measure, dict) and isinstance(measure.get("column"), str):
                    _append(measure["column"], "measure")
        elif node.type == "chart":
            if isinstance(cfg.get("axis"), str):
                _append(cfg["axis"], "axis")
            for measure in cfg.get("measures") or []:
                if isinstance(measure, str):
                    _append(measure, "measure")
        elif node.type in {"join", "lookup"}:
            if isinstance(cfg.get("left_key"), str):
                _append(cfg["left_key"], "join_key")
            if isinstance(cfg.get("right_key"), str):
                _append(cfg["right_key"], "join_key")
        elif node.type in {"filter", "split"}:
            if isinstance(cfg.get("column"), str):
                _append(cfg["column"], "filter")
        elif node.type == "sort":
            if isinstance(cfg.get("column"), str):
                _append(cfg["column"], "sort")
        elif node.type == "select_rename":
            cols = cfg.get("columns")
            if isinstance(cols, dict):
                for col in cols:
                    if isinstance(col, str):
                        _append(col, "select")
        elif node.type == "post_calc":
            if isinstance(cfg.get("numerator"), str):
                _append(cfg["numerator"], "measure")
            if isinstance(cfg.get("denominator"), str):
                _append(cfg["denominator"], "measure")
    return results


def normalize(
    base: ProposalBase,
    batch: ProposalBatch,
    vocabulary: Vocabulary,
    *,
    branch: bool,
    intent: str | None = None,
    target_group_ref: str | None = None,
    target_measure_ref: str | None = None,
    target_operation: str | None = None,
) -> list[Change]:
    graph = base.draft.definition
    nodes = {f"N{i}": n for i, n in enumerate(graph.nodes, 1)}
    edges = {f"E{i}": e for i, e in enumerate(graph.edges, 1)}
    refs = {code: n.id for code, n in nodes.items()}
    changes: list[Change] = []
    removed: set[str] = set()
    cut: set[str] = set()
    links: list[Connect] = []
    for op in batch.operations:
        if branch and op.op not in {"add_node", "add_edge"}:
            raise ValueError("分支只能新增节点和连线")
        if isinstance(op, Connect):
            links.append(op)
        elif isinstance(op, Disconnect):
            if op.edge in cut or op.edge not in edges:
                raise ValueError("待删除连线不存在或重复")
            cut.add(op.edge)
        elif isinstance(op, Remove):
            old = nodes[op.node]
            removed.add(old.id)
            changes.append(Change(kind="node", before=old, after=None))
        elif isinstance(op, Configure):
            if op.op == "add_node":
                if op.node in refs:
                    raise ValueError("节点代号重复")
                refs[op.node] = _id()
                previous = None
            else:
                previous = nodes[op.node]
            node = _configure(op, base, vocabulary, refs[op.node])
            changes.append(Change(kind="node", before=previous, after=node))
    for code, edge in edges.items():
        if code in cut or edge.source in removed or edge.target in removed:
            changes.append(Change(kind="edge", before=edge, after=None))
    for link in links:
        source, target = refs[link.source], refs[link.target]
        if branch and (
            link.target in nodes
            or (link.source in nodes and (source != base.anchor or link.source_port != base.anchor_port))
        ):
            raise ValueError("分支必须从选中节点引出")
        edge = Edge(
            id=_id(),
            source=source,
            target=target,
            source_port=link.source_port,
            target_port=link.target_port,
            ordinal=link.ordinal,
        )
        changes.append(Change(kind="edge", before=None, after=edge))
    if intent in {"summary", "bar"}:
        removed_edge_ids = {edges[code].id for code in cut}
        _check_department_proposal(base, batch, vocabulary, refs, removed_edge_ids, removed, intent=intent)
    elif intent in {"field_summary", "field_bar"}:
        removed_edge_ids = {edges[code].id for code in cut}
        _check_field_bound_proposal(
            base,
            batch,
            vocabulary,
            refs,
            removed_edge_ids,
            removed,
            intent=intent,
            target_group_ref=target_group_ref,
            target_measure_ref=target_measure_ref,
            target_operation=target_operation,
        )
    if len(changes) > 50:
        raise ValueError("关联改动过多")
    # 固定原值快照，不让调用方后续修改图对象同时改变前置条件。
    return [change.model_copy(deep=True) for change in changes]


def code_fingerprint(node: PythonNode | SqlNode) -> str:
    if isinstance(node, SqlNode):
        return digest("sql:" + re.sub(r'[\s"]+', "", node.config.sql.lower()))
    try:
        return digest("python:" + ast.dump(ast.parse(node.config.code)))
    except (SyntaxError, RecursionError, ValueError) as exc:
        raise ValueError("Python 代码无效") from exc


def draft_changes(
    base: ProposalBase, draft: DraftCode, context: AssistantInput, names: tuple[str, ...]
) -> list[Change]:
    graph = base.draft.definition
    target = next((n for n in graph.nodes if n.id == base.anchor), None)
    if not target:
        raise ValueError("请选择输入或待修改节点")
    kind = context.kind
    old = target if target.type == kind else None
    fields = {f"F{i}": name for i, name in enumerate(names, 1)}
    if kind == "sql":
        allowed = {"select", "from", "dataset", "count", "avg", "sum", "group", "by"}
        if any(t.lower() not in allowed and t not in fields for t in re.findall(r"[a-zA-Z_][a-zA-Z0-9_]*", draft.code)):
            raise ValueError("SQL 只能引用输入列代号")
    elif kind == "formula":
        expression(draft.code, set(fields))
    else:
        # 沙箱只接受小写标识符。先按临时代号验证列引用，拒绝猜测真实列名。
        if "input_" in draft.code:
            raise ValueError("请使用字段代号")
        coded = re.sub(r"\bF([0-9]+)\b", r"input_\1", draft.code)
        expressions(coded, {f"input_{i}" for i in range(1, len(names) + 1)}, context.protected)
    code = re.sub(r"\bF[0-9]+\b", lambda match: fields[match[0]], draft.code)
    config: dict[str, Any]
    if kind == "sql":
        config = {"sql": code, "code_source": "ai_draft"}
    elif kind == "python":
        groups = (
            PythonNode.model_validate(old.model_dump()).config.groups
            if old
            else [DEPARTMENT_NAME]
            if context.protected
            else []
        )
        config = {"code": code, "code_source": "ai_draft", "groups": groups}
    else:
        config = {"expression": code, "alias": old.config.get("alias") if old else "calculated"}
    parsed = registry.parse(kind, target.id if old else _id(), 1, config)
    node_data = parsed.model_dump(mode="json")
    if old and old.label:
        node_data["label"] = old.label
    node = DraftNode.model_validate(node_data)
    changes = [Change(kind="node", before=old, after=node)]
    if not old:
        if not base.anchor_port:
            raise ValueError("请选择输入端口")
        edge = Edge(
            id=_id(), source=target.id, target=node.id, source_port=base.anchor_port, target_port="main", ordinal=0
        )
        changes.append(Change(kind="edge", before=None, after=edge))
    return changes


def _same(a: BaseModel | None, b: BaseModel | None) -> bool:
    return fingerprint(a.model_dump(mode="json") if a else None) == fingerprint(
        b.model_dump(mode="json") if b else None
    )


def rebuild(base: ProposalBase, changes: list[Change]) -> DraftPlan:
    drafting = any(isinstance(c.after, DraftNode) and c.after.type in {"sql", "python", "formula"} for c in changes)
    return replay(base.draft.definition, changes, drafting=drafting)


def replay(graph: DraftPlan, changes: list[Change], *, drafting: bool = False) -> DraftPlan:
    nodes = {n.id: n for n in graph.nodes}
    edges = {e.id: e for e in graph.edges}
    if len(nodes) != len(graph.nodes) or len(edges) != len(graph.edges) or not changes:
        raise ValueError("提案基线无效")
    locked = {n.id for n in graph.nodes if n.type in {"sql", "python"}}
    while more := {e.source for e in graph.edges if e.target in locked} - locked:
        locked.update(more)
    touched: set[tuple[str, str]] = set()
    for change in changes:
        before, after = change.before, change.after
        item = before or after
        if item is None or (after and after.id != item.id) or (change.kind, item.id) in touched:
            raise ValueError("操作冲突")
        touched.add((change.kind, item.id))
        if isinstance(item, Edge):
            if (
                change.kind != "edge"
                or (before and after)
                or not _same(edges.get(item.id), before)
                or item.target in locked
                or (not drafting and item.source in nodes and nodes[item.source].type in {"sql", "python"})
            ):
                raise ValueError("连线前置条件不符")
        elif (
            change.kind != "node"
            or not _same(nodes.get(item.id), before)
            or (
                (item.id in locked or item.type in {"sql", "python"})
                and not (drafting and after and item.type in {"sql", "python", "formula"})
            )
            or (before and item.type in {"dataset", "excel"})
            or (
                after
                and (
                    not isinstance(after, DraftNode)
                    or item.type != after.type
                    or item.config_version != after.config_version
                )
            )
            or _same(before, after)
        ):
            raise ValueError("节点前置条件不符")
    positions = graph.positions.copy()
    for change in changes:
        if isinstance(change.before, Edge):
            del edges[change.before.id]
    for change in changes:
        if isinstance(change.before, DraftNode) and change.after is None:
            del nodes[change.before.id]
            positions.pop(change.before.id, None)
    next_x = max((p.x for p in graph.positions.values()), default=-240) + 280
    for change in changes:
        if isinstance(change.after, DraftNode):
            nodes[change.after.id] = change.after
            if change.before is None:
                positions[change.after.id] = Position(x=next_x, y=80)
                next_x += 280
        if isinstance(change.after, Edge):
            edges[change.after.id] = change.after
    return DraftPlan(schema_version=2, nodes=list(nodes.values()), edges=list(edges.values()), positions=positions)
