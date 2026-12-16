"""将本轮代号解析为受检操作。全程在副本上计算，不执行图或写入画布。"""

import ast
import json
import re
import secrets
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel

from app.ai.analysis import AssistantInput, ClarificationPrompt, FixedCombinePlan, NlPlanHints
from app.ai.proposal import (
    Chart,
    Condition,
    Configure,
    Connect,
    Deduplicate,
    Disconnect,
    DraftCode,
    Join,
    Lookup,
    OrgMatch,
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
    source_labels: dict[str, str] = field(default_factory=dict)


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


def _configure(
    op: Configure,
    base: ProposalBase,
    vocabulary: Vocabulary,
    identifier: str,
    *,
    value_literals: Mapping[str, str | int | float | bool] | None = None,
) -> DraftNode:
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
        case Deduplicate(keys=keys, order_by=order_by, descending=descending):
            resolved_keys = [columns[k] for k in keys]
            resolved_order = columns[order_by] if order_by is not None else resolved_keys[0]
            config = {"keys": resolved_keys, "order_by": resolved_order, "descending": descending}
        case OrgMatch(
            mode=mode,
            left_key=left_key,
            department_match_by=department_match_by,
            include_primary_department=include_primary_department,
            include_status=include_status,
            on_conflict=on_conflict,
        ):
            config = {
                "mode": "employee_no" if mode == "staff_code" else mode,
                "left_key": columns[left_key],
                "department_match_by": department_match_by,
                "include_primary_department": include_primary_department,
                "include_status": include_status,
                "on_conflict": on_conflict,
                "output_prefix": "matched",
            }
        case Summary(
            groups=groups,
            operation=operation,
            column=column,
            second_operation=second_operation,
            second_column=second_column,
            display=display,
        ):
            measures: list[dict[str, Any]] = [
                {"op": operation, "column": columns[column] if column else None, "alias": "total"}
            ]
            if second_operation is not None:
                measures.append(
                    {
                        "op": second_operation,
                        "column": columns[second_column] if second_column else None,
                        "alias": "denominator_total",
                    }
                )
            config = {
                "groups": [columns[g] for g in groups],
                "display": display,
                "measures": measures,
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
        case Condition(
            column=field,
            op=comparison,
            parameter=param,
            value_code=value_code,
        ):
            if param is not None:
                config = {"column": columns[field], "op": comparison, "parameter": vocabulary.parameters[param]}
            elif value_code is not None:
                if not value_literals or value_code not in value_literals:
                    raise ValueError("筛选值批准代号无效")
                config = {"column": columns[field], "op": comparison, "value": value_literals[value_code]}
            else:
                raise ValueError("筛选条件缺少有效参数或筛选值代号")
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
    if cut_edges or removed_nodes:
        raise ValueError("简单按部门汇总提案禁止删除已有节点或连线")
    allowed_refs = {vocabulary.department_ref, f"D1.{vocabulary.department_ref}"}
    primary_protected = vocabulary.protected if vocabulary.primary_protected is None else vocabulary.primary_protected
    expected_op = "distinct_person" if primary_protected else "count"
    primary_sources = {
        n.id
        for n in base.draft.definition.nodes
        if n.type == "dataset" and str(n.config.get("dataset_id")) == str(base.dataset_id)
    }
    added_sources: list[str] = []
    aggregates: list[str] = []
    charts: list[str] = []
    added_edges: list[tuple[str, str, str, str]] = []
    for op in batch.operations:
        if isinstance(op, Connect):
            added_edges.append((refs[op.source], op.source_port, refs[op.target], op.target_port))
            continue
        if not isinstance(op, Configure) or op.op != "add_node":
            raise ValueError("简单按部门汇总提案禁止修改或删除已有节点")
        nid = refs[op.node]
        if isinstance(op.config, Source):
            if base.draft.definition.nodes:
                raise ValueError("非空画布禁止重复添加数据集入口节点")
            added_sources.append(nid)
            primary_sources.add(nid)
        elif isinstance(op.config, Summary):
            if (
                len(op.config.groups) != 1
                or op.config.groups[0] not in allowed_refs
                or op.config.operation != expected_op
                or op.config.column is not None
                or op.config.second_operation is not None
                or op.config.second_column is not None
            ):
                raise ValueError("按部门汇总只能使用主来源已确认的部门维度与对应统计方式")
            aggregates.append(nid)
        elif isinstance(op.config, Chart):
            if intent != "bar":
                raise ValueError("按部门统计提案禁止擅自添加图表节点")
            if op.config.chart_type != "bar" or op.config.axis not in allowed_refs or op.config.measures != ["M1"]:
                raise ValueError("按部门柱状图横轴必须使用主来源已确认的部门维度且绑定 M1")
            charts.append(nid)
        else:
            raise ValueError(f"简单按部门汇总提案禁止包含未请求的复杂节点：{op.config.type}")
    if len(added_sources) > (0 if base.draft.definition.nodes else 1):
        raise ValueError("简单按部门汇总提案至多新增一个主来源入口节点")
    if len(aggregates) != 1 or (intent == "bar" and len(charts) != 1) or (intent == "summary" and charts):
        raise ValueError("缺少按部门汇总或柱状图节点，或包含多余节点")
    agg_id = aggregates[0]
    expected_edges: list[tuple[str, str, str, str]] = []
    agg_in = [e for e in added_edges if e[2] == agg_id]
    if len(agg_in) != 1 or agg_in[0][0] not in primary_sources or agg_in[0][1] != "output" or agg_in[0][3] != "main":
        raise ValueError("按部门汇总必须连接当前主来源数据集")
    expected_edges.append(agg_in[0])
    if intent == "bar":
        chart_id = charts[0]
        chart_in = [e for e in added_edges if e[2] == chart_id]
        if len(chart_in) != 1 or chart_in[0][0] != agg_id or chart_in[0][1] != "output" or chart_in[0][3] != "main":
            raise ValueError("按部门柱状图必须连接本次部门汇总节点")
        expected_edges.append(chart_in[0])
    if Counter(added_edges) != Counter(expected_edges):
        raise ValueError("简单按部门汇总提案包含未授权的额外连线")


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
    if cut_edges or removed_nodes:
        raise ValueError("简单业务维度汇总提案禁止删除已有节点或连线")
    allowed_group_refs = {target_group_ref, f"D1.{target_group_ref}"}
    allowed_measure_refs = (
        {target_measure_ref, f"D1.{target_measure_ref}"} if target_measure_ref is not None else {None}
    )
    primary_sources = _primary_source_nodes(base, vocabulary)
    added_sources: list[str] = []
    aggregates: list[str] = []
    charts: list[str] = []
    added_edges: list[tuple[str, str, str, str]] = []
    for op in batch.operations:
        if isinstance(op, Connect):
            added_edges.append((refs[op.source], op.source_port, refs[op.target], op.target_port))
            continue
        if not isinstance(op, Configure) or op.op != "add_node":
            raise ValueError("简单业务维度汇总提案禁止修改或删除已有节点")
        nid = refs[op.node]
        if isinstance(op.config, Source):
            if base.dataset_id is None:
                raise ValueError("纯文件画布不能引入后台数据集")
            if base.draft.definition.nodes:
                raise ValueError("非空画布禁止重复添加数据集入口节点")
            added_sources.append(nid)
            primary_sources.add(nid)
        elif isinstance(op.config, Summary):
            if (
                len(op.config.groups) != 1
                or op.config.groups[0] not in allowed_group_refs
                or op.config.operation != target_operation
                or op.config.column not in allowed_measure_refs
                or op.config.second_operation is not None
                or op.config.second_column is not None
            ):
                raise ValueError("业务维度汇总必须严格绑定已确认的字段与统计方式，禁止猜测其他字段")
            aggregates.append(nid)
        elif isinstance(op.config, Chart):
            if intent != "field_bar":
                raise ValueError("业务维度汇总提案禁止擅自添加图表节点")
            if (
                op.config.chart_type != "bar"
                or op.config.axis not in allowed_group_refs
                or op.config.measures != ["M1"]
            ):
                raise ValueError("柱状图横轴必须绑定已确认的业务维度且度量绑定 M1")
            charts.append(nid)
        else:
            raise ValueError(f"简单业务维度汇总提案禁止包含未请求的复杂节点：{op.config.type}")
    if len(added_sources) > (0 if base.draft.definition.nodes else 1):
        raise ValueError("简单业务维度汇总提案至多新增一个主来源入口节点")
    if len(aggregates) != 1 or (intent == "field_bar" and len(charts) != 1) or (intent == "field_summary" and charts):
        raise ValueError("缺少按业务维度汇总或柱状图节点，或包含多余节点")
    agg_id = aggregates[0]
    expected_edges: list[tuple[str, str, str, str]] = []
    agg_in = [e for e in added_edges if e[2] == agg_id]
    if len(agg_in) != 1 or agg_in[0][0] not in primary_sources or agg_in[0][1] != "output" or agg_in[0][3] != "main":
        raise ValueError("业务维度汇总必须连接当前画布主来源节点")
    expected_edges.append(agg_in[0])
    if intent == "field_bar":
        chart_id = charts[0]
        chart_in = [e for e in added_edges if e[2] == chart_id]
        if len(chart_in) != 1 or chart_in[0][0] != agg_id or chart_in[0][1] != "output" or chart_in[0][3] != "main":
            raise ValueError("柱状图必须连接本次新增的业务维度汇总节点")
        expected_edges.append(chart_in[0])
    if Counter(added_edges) != Counter(expected_edges):
        raise ValueError("简单业务维度汇总提案包含未授权的额外连线")


def _check_simple_fixed_proposal(
    base: ProposalBase,
    batch: ProposalBatch,
    refs: dict[str, str],
    cut_edges: set[str],
    removed_nodes: set[str],
    *,
    intent: Literal["line", "sort", "output", "branch", "remove"],
) -> None:
    """严格约束简单固定单步意图（line / sort / output / branch / remove），
    防止借简单意图返回多节点复杂改图绕过 Q18 方案确认。"""
    existing_by_id = {n.id: n for n in base.draft.definition.nodes}
    if intent == "line":
        if cut_edges or removed_nodes:
            raise ValueError("改图类型为折线图禁止删除节点或连线")
        if len(batch.operations) != 1:
            raise ValueError("改为折线图只能包含单个图表节点更新操作，禁止借此绕过复杂方案确认")
        op = batch.operations[0]
        if not isinstance(op, Configure) or op.op != "update_node" or not isinstance(op.config, Chart):
            raise ValueError("改为折线图只能更新已有图表节点")
        if op.config.chart_type != "line":
            raise ValueError("图表类型必须更新为折线图（line）")
        target_id = refs[op.node]
        if target_id not in existing_by_id or existing_by_id[target_id].type != "chart":
            raise ValueError("目标节点不是已有图表节点")
        if base.anchor and target_id != base.anchor:
            raise ValueError("改为折线图只能修改当前选中的图表节点")
        return

    if intent == "remove":
        if len(batch.operations) != 1 or not isinstance(batch.operations[0], Remove):
            raise ValueError("删除选中节点只能包含单个删除操作，禁止附带新增或修改节点")
        target_id = refs[batch.operations[0].node]
        if base.anchor and target_id != base.anchor:
            raise ValueError("只能删除当前选中的节点")
        return

    # sort / output / branch：仅允许精确新增 1 个对应节点 + 1 条来自选中锚点的连线
    if cut_edges or removed_nodes:
        raise ValueError("简单单步新增节点提案禁止删除已有节点或连线")
    added_nodes: list[tuple[str, Configure]] = []
    added_edges: list[Connect] = []
    for op in batch.operations:
        if isinstance(op, Connect):
            added_edges.append(op)
        elif isinstance(op, Configure) and op.op == "add_node":
            added_nodes.append((refs[op.node], op))
        else:
            raise ValueError("简单单步提案仅允许新增目标节点与一条连线，禁止借此执行复杂结构改动")
    if len(added_nodes) != 1 or len(added_edges) != 1:
        raise ValueError("简单单步提案必须恰好包含 1 个新增节点与 1 条连线，禁止借此绕过复杂方案确认")
    new_nid, cfg_op = added_nodes[0]
    link = added_edges[0]
    if intent == "sort":
        if not isinstance(cfg_op.config, Sort) or not cfg_op.config.descending:
            raise ValueError("降序排序提案必须新增单个降序 sort 节点")
    else:
        if not isinstance(cfg_op.config, Output):
            raise ValueError("输出/分支输出提案必须新增单个 output 节点")
    src_id, tgt_id = refs[link.source], refs[link.target]
    if tgt_id != new_nid or link.target_port != "main":
        raise ValueError("新增连线必须连接到本次新增目标节点的 main 端口")
    if base.anchor:
        expected_port = base.anchor_port or "output"
        if src_id != base.anchor or link.source_port != expected_port:
            raise ValueError("新增单步节点必须连接自当前选中的锚点与端口")
    elif src_id not in existing_by_id:
        raise ValueError("新增单步节点必须连接到已有上游节点")


def _check_fixed_combine_proposal(
    base: ProposalBase,
    batch: ProposalBatch,
    vocabulary: Vocabulary,
    refs: dict[str, str],
    cut_edges: set[str],
    removed_nodes: set[str],
    *,
    intent: Literal["join", "union", "lookup"],
    fixed_combine: FixedCombinePlan | None,
) -> None:
    """严格按已确认的固定跨来源组合方案核验模型输出（来源节点、关联/查维键、顺序与精确步骤闭合）。"""
    _ = base
    if fixed_combine is None or fixed_combine.intent != intent:
        raise ValueError("缺少已确认的跨来源组合方案规格")
    if cut_edges or removed_nodes:
        raise ValueError("跨来源组合提案禁止删除已有节点或连线")

    added_nodes: dict[str, Configure] = {}
    added_edges: list[tuple[str, str, str, str, int]] = []
    for op in batch.operations:
        if isinstance(op, Connect):
            added_edges.append((refs[op.source], op.source_port, refs[op.target], op.target_port, op.ordinal))
            continue
        if not isinstance(op, Configure) or op.op != "add_node":
            raise ValueError("跨来源组合提案禁止修改、替换或删除已有来源或节点")
        nid = refs[op.node]
        added_nodes[nid] = op

    if intent == "join":
        if len(fixed_combine.source_node_ids) != 2 or not fixed_combine.left_key or not fixed_combine.right_key:
            raise ValueError("已确认的跨来源关联方案规格不完整")
        if len(added_nodes) != 1:
            raise ValueError("跨来源关联提案只能新增一个已确认的 join 节点，禁止加入未确认步骤")
        join_id, join_op = next(iter(added_nodes.items()))
        if not isinstance(join_op.config, Join):
            raise ValueError("跨来源关联提案必须新增 join 节点")
        if (
            join_op.config.left_key != fixed_combine.left_key
            or join_op.config.right_key != fixed_combine.right_key
            or join_op.config.how != fixed_combine.how
        ):
            raise ValueError("模型输出的关联键或关联方式与用户确认方案不一致")
        left_src, right_src = fixed_combine.source_node_ids
        expected_edges = [
            (left_src, "output", join_id, "left", 0),
            (right_src, "output", join_id, "right", 0),
        ]
        if Counter(added_edges) != Counter(expected_edges):
            raise ValueError("模型输出的关联来源或端口连线与用户确认方案不一致")
        return

    if intent == "union":
        if len(fixed_combine.source_node_ids) < 2:
            raise ValueError("已确认的追加合并方案至少需要两个来源")
        if len(added_nodes) != 1:
            raise ValueError("追加合并提案只能新增一个 union 节点，禁止替换来源或加入未确认操作")
        union_id, union_op = next(iter(added_nodes.items()))
        if not isinstance(union_op.config, Union):
            raise ValueError("追加合并提案必须新增 union 节点")
        expected_edges = [
            (src_id, "output", union_id, "main", idx) for idx, src_id in enumerate(fixed_combine.source_node_ids)
        ]
        if Counter(added_edges) != Counter(expected_edges):
            raise ValueError("模型输出的追加合并来源、端口或合并顺序与用户确认方案不一致")
        return

    # intent == "lookup"
    if len(fixed_combine.source_node_ids) != 2 or not fixed_combine.left_key or not fixed_combine.right_key:
        raise ValueError("已确认的受控查维方案规格不完整")
    left_src, right_src = fixed_combine.source_node_ids
    lookups = [(nid, op.config) for nid, op in added_nodes.items() if isinstance(op.config, Lookup)]
    aggs = [(nid, op.config) for nid, op in added_nodes.items() if isinstance(op.config, Summary)]
    filters = [(nid, op.config) for nid, op in added_nodes.items() if isinstance(op.config, Condition)]
    if len(lookups) != 1 or len(aggs) != 1:
        raise ValueError("受控查维提案必须恰好包含 1 个 lookup 节点与 1 个按部门保护汇总节点")
    if len(filters) > (1 if fixed_combine.allow_right_param_filter else 0):
        raise ValueError("受控查维提案包含未在确认方案中声明的筛选节点")
    if len(added_nodes) != len(lookups) + len(aggs) + len(filters):
        raise ValueError("受控查维提案包含未确认的额外节点类型")
    lookup_id, lookup_cfg = lookups[0]
    if lookup_cfg.left_key != fixed_combine.left_key or lookup_cfg.right_key != fixed_combine.right_key:
        raise ValueError("模型输出的查维键与用户确认方案不一致")
    agg_id, agg_cfg = aggs[0]
    allowed_group_refs = {fixed_combine.left_key, _norm_primary_code(fixed_combine.left_key)}
    if (
        len(agg_cfg.groups) != 1
        or agg_cfg.groups[0] not in allowed_group_refs
        or agg_cfg.operation != "distinct_person"
        or agg_cfg.column is not None
    ):
        raise ValueError("受控查维下游汇总必须按已确认部门维度执行 distinct_person 保护汇总")
    expected_edges = [
        (left_src, "output", lookup_id, "left", 0),
        (lookup_id, "output", agg_id, "main", 0),
    ]
    if filters:
        flt_id, flt_cfg = filters[0]
        if (
            flt_cfg.column != fixed_combine.right_key
            or flt_cfg.parameter is None
            or flt_cfg.parameter not in vocabulary.parameters
            or flt_cfg.value_code is not None
        ):
            raise ValueError("查维右表筛选必须严格绑定已确认右表键与声明参数，禁止注入未确认条件")
        expected_edges.append((right_src, "output", flt_id, "main", 0))
        expected_edges.append((flt_id, "output", lookup_id, "right", 0))
    else:
        expected_edges.append((right_src, "output", lookup_id, "right", 0))
    if Counter(added_edges) != Counter(expected_edges):
        raise ValueError("受控查维提案连线与已确认方案拓扑不一致")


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
        usage: Literal[
            "group_by",
            "measure",
            "axis",
            "join_key",
            "filter",
            "deduplicate",
            "org_match",
            "sort",
            "select",
            "code_input",
        ],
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
        elif node.type == "deduplicate":
            for kcol in cfg.get("keys") or []:
                if isinstance(kcol, str):
                    _append(kcol, "deduplicate")
            if isinstance(cfg.get("order_by"), str):
                _append(cfg["order_by"], "sort")
        elif node.type == "org_match":
            if isinstance(cfg.get("left_key"), str):
                _append(cfg["left_key"], "org_match")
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


def _norm_primary_code(code: str | None) -> str | None:
    if code is None:
        return None
    return code[3:] if code.startswith("D1.") else code


def _check_nl_proposal(
    base: ProposalBase,
    batch: ProposalBatch,
    vocabulary: Vocabulary,
    refs: dict[str, str],
    cut_edges: set[str],
    removed_nodes: set[str],
    *,
    nl_hints: NlPlanHints | None,
) -> None:
    """严格核验自然语言多步提案的真实图拓扑、阶段顺序、来源端口、字段配置与精确动作集合，防孤立/绕过/多余动作。"""
    if nl_hints is None:
        raise ValueError("缺少自然语言受控规划提示")
    if vocabulary.protected or vocabulary.primary_protected:
        raise ValueError("涉人数据禁止使用自然语言条件提案")
    if cut_edges or removed_nodes:
        raise ValueError("自然语言条件提案只能增量构建分析分支，禁止删除已有节点或连线")

    added_sources: list[tuple[str, Source]] = []
    added_joins: list[tuple[str, Join]] = []
    added_conditions: list[tuple[str, Condition]] = []
    added_unions: list[tuple[str, Union]] = []
    added_dedups: list[tuple[str, Deduplicate]] = []
    added_org_matches: list[tuple[str, OrgMatch]] = []
    added_aggs: list[tuple[str, Summary]] = []
    added_ratios: list[tuple[str, Ratio]] = []
    added_sorts: list[tuple[str, Sort]] = []
    added_charts: list[tuple[str, Chart]] = []
    added_outputs: list[tuple[str, Output]] = []
    added_node_ids: set[str] = set()
    added_edges: list[tuple[str, str, str, str]] = []

    for op in batch.operations:
        if isinstance(op, Connect):
            added_edges.append((refs[op.source], op.source_port, refs[op.target], op.target_port))
            continue
        if not isinstance(op, Configure) or op.op != "add_node":
            raise ValueError("自然语言条件提案禁止修改或删除已有节点")
        nid = refs[op.node]
        added_node_ids.add(nid)
        cfg = op.config
        if isinstance(cfg, Source):
            if base.dataset_id is None:
                raise ValueError("纯文件画布不能引入后台数据集")
            if base.draft.definition.nodes:
                raise ValueError("非空画布禁止重复添加数据集入口节点")
            added_sources.append((nid, cfg))
        elif isinstance(cfg, Join):
            added_joins.append((nid, cfg))
        elif isinstance(cfg, Condition):
            added_conditions.append((nid, cfg))
        elif isinstance(cfg, Union):
            added_unions.append((nid, cfg))
        elif isinstance(cfg, Deduplicate):
            added_dedups.append((nid, cfg))
        elif isinstance(cfg, OrgMatch):
            added_org_matches.append((nid, cfg))
        elif isinstance(cfg, Summary):
            added_aggs.append((nid, cfg))
        elif isinstance(cfg, Ratio):
            added_ratios.append((nid, cfg))
        elif isinstance(cfg, Sort):
            added_sorts.append((nid, cfg))
        elif isinstance(cfg, Chart):
            added_charts.append((nid, cfg))
        elif isinstance(cfg, Output):
            added_outputs.append((nid, cfg))
        else:
            raise ValueError(f"自然语言条件提案包含未请求的节点类型：{cfg.type}")

    # 构建归一化后的全图入边表（含本批新增边）并验证不允许存在重复/旁路边
    incoming_by_target: dict[str, list[tuple[str, str, str]]] = {}
    for edge in base.draft.definition.edges:
        incoming_by_target.setdefault(edge.target, []).append((edge.source, edge.source_port, edge.target_port))
    for src, src_port, tgt, tgt_port in added_edges:
        if tgt not in added_node_ids:
            raise ValueError("自然语言条件提案禁止向已有节点注入新连线")
        incoming_by_target.setdefault(tgt, []).append((src, src_port, tgt_port))

    verified_nodes: set[str] = set()
    verified_edges: list[tuple[str, str, str, str]] = []

    def _require_single_input(
        node_id: str,
        allowed_heads: set[tuple[str, str]],
        *,
        expected_target_port: str = "main",
        err_msg: str,
    ) -> None:
        in_edges = incoming_by_target.get(node_id, [])
        if len(in_edges) != 1:
            raise ValueError(err_msg)
        src, src_port, tgt_port = in_edges[0]
        if tgt_port != expected_target_port or (src, src_port) not in allowed_heads:
            raise ValueError(err_msg)
        verified_edges.append((src, src_port, node_id, tgt_port))

    # 阶段 0：入口来源节点校验
    primary_sources = _primary_source_nodes(base, vocabulary)
    if not base.draft.definition.nodes:
        if len(added_sources) != 1:
            raise ValueError("空画布自然语言提案必须恰好新增一个主数据集入口节点")
        src_nid = added_sources[0][0]
        primary_sources = {src_nid}
        verified_nodes.add(src_nid)
    elif added_sources:
        raise ValueError("非空画布禁止新增额外数据集入口节点")
    if not primary_sources:
        raise ValueError("自然语言条件提案缺少有效的主来源节点")

    secondary_sources = {
        n.id for n in base.draft.definition.nodes if n.type in {"dataset", "excel"} and n.id not in primary_sources
    }
    stage_heads: set[tuple[str, str]] = {(nid, "output") for nid in primary_sources}

    # 阶段 0.5：跨表关联（join）
    if nl_hints.join is not None:
        if len(added_joins) != 1:
            raise ValueError("提案必须恰好包含一个已绑定的关联节点")
        join_id, join_cfg = added_joins[0]
        expected_join = (
            _norm_primary_code(nl_hints.join.left_key),
            _norm_primary_code(nl_hints.join.right_key),
            nl_hints.join.how,
        )
        actual_join = (_norm_primary_code(join_cfg.left_key), _norm_primary_code(join_cfg.right_key), join_cfg.how)
        if actual_join != expected_join:
            raise ValueError("提案关联配置与已绑定的匹配键不一致")
        right_binding = vocabulary.bindings.get(nl_hints.join.right_key)
        if right_binding is None:
            raise ValueError("提案关联右键缺少有效的来源绑定")
        if right_binding.source_kind == "excel" or right_binding.dataset_id is None:
            expected_right_sources = (
                {right_binding.source_node_id} & secondary_sources
                if right_binding.source_node_id is not None
                else set()
            )
        else:
            expected_right_sources = {
                n.id
                for n in base.draft.definition.nodes
                if n.type == "dataset"
                and str(n.config.get("dataset_id")) == str(right_binding.dataset_id)
                and n.id in secondary_sources
            }
        if not expected_right_sources:
            raise ValueError("提案关联右键所属来源节点不在当前画布辅助来源中")
        j_edges = incoming_by_target.get(join_id, [])
        left_in = [e for e in j_edges if e[2] == "left"]
        right_in = [e for e in j_edges if e[2] == "right"]
        if (
            len(j_edges) != 2
            or len(left_in) != 1
            or len(right_in) != 1
            or (left_in[0][0], left_in[0][1]) not in stage_heads
        ):
            raise ValueError("提案关联节点的左右输入端口必须分别连接主来源与辅助来源")
        if right_in[0][1] != right_binding.port or right_in[0][0] not in expected_right_sources:
            raise ValueError("提案关联右输入端口所连来源节点与右键所属来源不一致")
        verified_nodes.add(join_id)
        verified_edges.append((left_in[0][0], left_in[0][1], join_id, "left"))
        verified_edges.append((right_in[0][0], right_in[0][1], join_id, "right"))
        stage_heads = {(join_id, "output")}
    elif added_joins:
        raise ValueError("未请求跨表关联时禁止擅自添加 join 节点")

    def _verify_filter_stage(current_stage_heads: set[tuple[str, str]]) -> set[tuple[str, str]]:
        if nl_hints.filters:
            expected_counter = Counter(
                (_norm_primary_code(f.column), f.op, f.value_code, f.parameter) for f in nl_hints.filters
            )
            actual_counter = Counter(
                (_norm_primary_code(cfg.column), cfg.op, cfg.value_code, cfg.parameter) for _, cfg in added_conditions
            )
            if len(added_conditions) != len(nl_hints.filters) or actual_counter != expected_counter:
                raise ValueError("提案筛选条件节点数量或列/算子/批准值代号与已解析条件不一致")

            if nl_hints.wants_split:
                if added_unions or len(added_conditions) != 1 or added_conditions[0][1].type != "split":
                    raise ValueError("分流提案必须恰好包含一个 split 节点且不包含 union")
                split_id = added_conditions[0][0]
                _require_single_input(split_id, current_stage_heads, err_msg="分流节点必须直接连接上游来源端口")
                verified_nodes.add(split_id)
                return {(split_id, "matched"), (split_id, "unmatched")}
            if nl_hints.filter_combine == "union":
                if any(cfg.type != "filter" for _, cfg in added_conditions):
                    raise ValueError("双值对比或互斥 OR 提案的各分支必须为 filter 节点")
                if len(added_unions) != 1:
                    raise ValueError("双值对比或互斥 OR 提案必须恰好包含一个 union 节点合并筛选分支")
                cond_ids = {nid for nid, _ in added_conditions}
                for nid in cond_ids:
                    _require_single_input(
                        nid,
                        current_stage_heads,
                        err_msg="并联合并筛选分支必须直接连接上游阶段输出端口",
                    )
                    verified_nodes.add(nid)
                union_id = added_unions[0][0]
                u_edges = incoming_by_target.get(union_id, [])
                u_sources = [src for src, src_port, tgt_port in u_edges if src_port == "output" and tgt_port == "main"]
                if len(u_edges) != len(cond_ids) or len(u_sources) != len(cond_ids) or set(u_sources) != cond_ids:
                    raise ValueError("双值对比 union 节点必须精确合并全部筛选分支，禁止遗漏、重复或绕过筛选")
                for src, src_port, tgt_port in u_edges:
                    verified_edges.append((src, src_port, union_id, tgt_port))
                verified_nodes.add(union_id)
                return {(union_id, "output")}
            if added_unions:
                raise ValueError("非双值对比提案禁止擅自添加 union 节点")
            if any(cfg.type != "filter" for _, cfg in added_conditions):
                raise ValueError("筛选提案必须使用 filter 节点")
            # 所有 AND 筛选节点必须构成唯一无分支串行链，从 current_stage_heads 出发并经过全部 filter 节点
            remaining = {nid for nid, _ in added_conditions}
            current_heads = set(current_stage_heads)
            tail_id: str | None = None
            while remaining:
                next_candidates = [
                    nid
                    for nid in remaining
                    if len(incoming_by_target.get(nid, [])) == 1
                    and incoming_by_target[nid][0][2] == "main"
                    and (incoming_by_target[nid][0][0], incoming_by_target[nid][0][1]) in current_heads
                ]
                if len(next_candidates) != 1:
                    raise ValueError("筛选节点必须串联接入主数据流且遵守声明的筛选/去重顺序，禁止孤立筛选或倒置顺序")
                step_id = next_candidates[0]
                src, src_port, tgt_port = incoming_by_target[step_id][0]
                verified_nodes.add(step_id)
                verified_edges.append((src, src_port, step_id, tgt_port))
                remaining.remove(step_id)
                current_heads = {(step_id, "output")}
                tail_id = step_id
            assert tail_id is not None
            return {(tail_id, "output")}
        if added_conditions or added_unions:
            raise ValueError("未声明筛选条件时禁止模型擅自添加 filter/split/union 节点")
        return current_stage_heads

    def _verify_dedup_stage(current_stage_heads: set[tuple[str, str]]) -> set[tuple[str, str]]:
        if nl_hints.dedup_keys:
            if len(added_dedups) != 1:
                raise ValueError("提案必须恰好包含一个去重节点")
            dedup_id, dedup_cfg = added_dedups[0]
            expected_keys = tuple(_norm_primary_code(k) for k in nl_hints.dedup_keys)
            actual_keys = tuple(_norm_primary_code(k) for k in dedup_cfg.keys)
            expected_order = _norm_primary_code(nl_hints.dedup_order_by) or expected_keys[0]
            actual_order = _norm_primary_code(dedup_cfg.order_by) or (actual_keys[0] if actual_keys else None)
            if (
                actual_keys != expected_keys
                or actual_order != expected_order
                or dedup_cfg.descending != nl_hints.dedup_descending
            ):
                raise ValueError("提案去重键、排序列或保留方向与已绑定配置不一致")
            _require_single_input(
                dedup_id,
                current_stage_heads,
                err_msg="去重节点必须严格承接声明顺序的上游输出，禁止孤立、绕过或倒置筛选与去重顺序",
            )
            verified_nodes.add(dedup_id)
            return {(dedup_id, "output")}
        if added_dedups:
            raise ValueError("未请求去重时禁止擅自添加 deduplicate 节点")
        return current_stage_heads

    # 阶段 1–2：严格按已解析的显式顺序校验筛选与去重（支持「先筛选再去重」与「先去重再筛选」，严禁倒置）
    if nl_hints.dedup_before_filter:
        stage_heads = _verify_dedup_stage(stage_heads)
        stage_heads = _verify_filter_stage(stage_heads)
    else:
        stage_heads = _verify_filter_stage(stage_heads)
        stage_heads = _verify_dedup_stage(stage_heads)

    # 阶段 3：经办/部门匹配（org_match）
    if nl_hints.org_match is not None:
        if len(added_org_matches) != 1:
            raise ValueError("提案必须恰好包含一个经办/部门匹配节点")
        org_id, org_cfg = added_org_matches[0]
        if (
            org_cfg.mode != nl_hints.org_match.mode
            or _norm_primary_code(org_cfg.left_key) != _norm_primary_code(nl_hints.org_match.left_key)
            or org_cfg.department_match_by != nl_hints.org_match.department_match_by
            or org_cfg.include_primary_department != nl_hints.org_match.include_primary_department
            or org_cfg.include_status != nl_hints.org_match.include_status
        ):
            raise ValueError("提案经办/部门匹配配置与已绑定字段不一致")
        _require_single_input(org_id, stage_heads, err_msg="经办匹配节点必须承接上游输出")
        verified_nodes.add(org_id)
        stage_heads = {(org_id, "output")}
    elif added_org_matches:
        raise ValueError("未请求经办匹配时禁止擅自添加 org_match 节点")

    # 阶段 4：分组汇总（aggregate）
    if nl_hints.agg_op is not None:
        if len(added_aggs) != 1:
            raise ValueError("提案必须恰好包含一个分组汇总节点")
        agg_id, agg_cfg = added_aggs[0]
        expected_agg = (
            tuple(_norm_primary_code(g) for g in nl_hints.group_by),
            nl_hints.agg_op,
            _norm_primary_code(nl_hints.measure),
            nl_hints.second_agg_op,
            _norm_primary_code(nl_hints.second_measure),
        )
        actual_agg = (
            tuple(_norm_primary_code(g) for g in agg_cfg.groups),
            agg_cfg.operation,
            _norm_primary_code(agg_cfg.column),
            agg_cfg.second_operation,
            _norm_primary_code(agg_cfg.second_column),
        )
        if actual_agg != expected_agg:
            raise ValueError("提案分组汇总必须严格绑定已确认的业务维度、度量与统计方式，禁止猜测其他字段")
        _require_single_input(
            agg_id,
            stage_heads,
            err_msg="分组汇总节点必须真实连接前置筛选/合并/去重节点的输出，禁止绕过前置步骤",
        )
        verified_nodes.add(agg_id)
        stage_heads = {(agg_id, "output")}
    elif added_aggs:
        raise ValueError("未请求分组汇总时禁止擅自添加 aggregate 节点")

    # 阶段 4.5：比值/覆盖率后置计算（post_calc）
    if nl_hints.wants_ratio:
        if len(added_ratios) != 1:
            raise ValueError("比值/覆盖率提案必须恰好包含一个 post_calc 计算比值节点")
        ratio_id, ratio_cfg = added_ratios[0]
        if ratio_cfg.numerator != "M1" or ratio_cfg.denominator != "M2":
            raise ValueError("计算比值节点必须严格使用分子 M1 与分母 M2")
        _require_single_input(
            ratio_id,
            stage_heads,
            err_msg="计算比值节点必须直接连接分组汇总节点输出",
        )
        verified_nodes.add(ratio_id)
        stage_heads = {(ratio_id, "output")}
    elif added_ratios:
        raise ValueError("未请求比值计算时禁止擅自添加 post_calc 节点")

    # 阶段 5：排序（sort：同时严格核验排序字段、排序方向与入边来源）
    default_metric_ref = "M3" if nl_hints.wants_ratio else "M1"
    if nl_hints.sort_descending is not None:
        if len(added_sorts) != 1:
            raise ValueError("提案必须恰好包含一个排序节点")
        sort_id, sort_cfg = added_sorts[0]
        expected_sort_col = (
            _norm_primary_code(nl_hints.sort_column)
            if nl_hints.sort_column is not None
            else (default_metric_ref if nl_hints.agg_op is not None else None)
        )
        if sort_cfg.descending != nl_hints.sort_descending:
            raise ValueError("提案排序方向与用户要求不一致")
        if expected_sort_col is not None and _norm_primary_code(sort_cfg.column) != expected_sort_col:
            raise ValueError("提案排序字段与已确认指标或列不一致")
        _require_single_input(sort_id, stage_heads, err_msg="排序节点必须承接上游汇总或数据流输出")
        verified_nodes.add(sort_id)
        stage_heads = {(sort_id, "output")}
    elif added_sorts:
        raise ValueError("未请求排序时禁止擅自添加 sort 节点")

    # 阶段 6：图表展示（chart）
    if nl_hints.chart_type is not None:
        if len(added_charts) != 1:
            raise ValueError("提案必须恰好包含一个图表展示节点")
        chart_id, chart_cfg = added_charts[0]
        allowed_axes = {_norm_primary_code(g) for g in nl_hints.group_by} if nl_hints.group_by else {None}
        if chart_cfg.chart_type != nl_hints.chart_type or _norm_primary_code(chart_cfg.axis) not in allowed_axes:
            raise ValueError("提案图表类型或横轴与已确认业务维度不一致")
        if nl_hints.agg_op is not None and chart_cfg.measures != [default_metric_ref]:
            raise ValueError(f"提案图表度量必须引用本次汇总指标 {default_metric_ref}")
        _require_single_input(chart_id, stage_heads, err_msg="图表节点必须承接上游汇总或排序节点输出")
        verified_nodes.add(chart_id)
        stage_heads = {(chart_id, "output")}
    elif added_charts:
        raise ValueError("未请求图表展示时禁止擅自添加 chart 节点")

    # 阶段 7：输出（output）
    if nl_hints.wants_output:
        if len(added_outputs) != 1:
            raise ValueError("提案必须恰好包含一个输出节点")
        out_id = added_outputs[0][0]
        _require_single_input(out_id, stage_heads, err_msg="输出节点必须承接最终处理节点输出")
        verified_nodes.add(out_id)
    elif added_outputs:
        raise ValueError("未请求输出节点时禁止擅自添加 output 节点")

    # 阶段 8：全局精确闭合核验（零孤立节点、零多余连线）
    if added_node_ids != verified_nodes:
        raise ValueError("自然语言条件提案包含未接入主链路的孤立节点或多余节点")
    if Counter(added_edges) != Counter(verified_edges):
        raise ValueError("自然语言条件提案包含未授权的额外连线或旁路连接")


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
    nl_hints: NlPlanHints | None = None,
    fixed_combine: FixedCombinePlan | None = None,
    value_literals: Mapping[str, str | int | float | bool] | None = None,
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
            node = _configure(op, base, vocabulary, refs[op.node], value_literals=value_literals)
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
    elif intent in {"line", "sort", "output", "branch", "remove"}:
        removed_edge_ids = {edges[code].id for code in cut}
        _check_simple_fixed_proposal(
            base,
            batch,
            refs,
            removed_edge_ids,
            removed,
            intent=intent,  # type: ignore[arg-type]
        )
    elif intent in {"join", "union", "lookup"}:
        removed_edge_ids = {edges[code].id for code in cut}
        _check_fixed_combine_proposal(
            base,
            batch,
            vocabulary,
            refs,
            removed_edge_ids,
            removed,
            intent=intent,  # type: ignore[arg-type]
            fixed_combine=fixed_combine,
        )
    elif intent == "nl_proposal":
        removed_edge_ids = {edges[code].id for code in cut}
        _check_nl_proposal(base, batch, vocabulary, refs, removed_edge_ids, removed, nl_hints=nl_hints)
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
