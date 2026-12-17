"""端口图的协议与受检原语。受保护状态独立于可改名的列。"""

import hashlib
import math
import operator
import re
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date
from typing import Annotated, Any, Literal
from uuid import UUID

import polars as pl
from pydantic import Field, TypeAdapter, model_validator
from pydantic_core import to_json

from app.engine.analytics.advanced_stats import AdvancedStatsNode, apply_advanced_stats
from app.engine.analytics.formula import derive
from app.engine.analytics.ml_ops import MlNode, apply_ml_op
from app.engine.analytics.nodes import (
    AggregateConfig,
    AggregateNode,
    ChartNode,
    DatasetNode,
    FilterNode,
    FormulaNode,
    JoinNode,
    Key,
    LookupNode,
    Node,
    OrgMatchNode,
    OutputNode,
    PythonConfig,
    PythonNode,
    RatioNode,
    Scalar,
    SelectNode,
    SortNode,
    SourceNode,
    SplitNode,
    SqlNode,
    StandardizeNode,
    SubflowNode,
    UnionNode,
    WindowStatsNode,
    registry,
)
from app.engine.analytics.processing import ProcessingNode, process_with_notes
from app.engine.analytics.python_sandbox import compute, expressions
from app.engine.analytics.registry import NodeLabel, Strict
from app.engine.analytics.rules import apply_standardization_with_stats
from app.engine.analytics.sandbox import (
    DEPARTMENT_KEY,
    DEPARTMENT_MATCH,
    DEPARTMENT_NAME,
    ROW_DEPARTMENT,
    Limits,
    View,
    aggregate_with_protection,
)
from app.engine.analytics.stats import PERSON_AGGREGATE_FORBIDDEN_METRICS, apply_window_stats

_OPS = {
    "eq": operator.eq,
    "ne": operator.ne,
    "gt": operator.gt,
    "ge": operator.ge,
    "lt": operator.lt,
    "le": operator.le,
}


class Edge(Strict):
    id: Key
    source: Key
    source_port: Key
    target: Key
    target_port: Key
    ordinal: int = Field(ge=0, lt=128, strict=True)


def _is_none_value(value: object) -> bool:
    return value is None


class Parameter(Strict):
    name: Key
    kind: Literal["department", "dimension", "number"]
    default_value: Scalar | None = Field(default=None, exclude_if=_is_none_value)

    @model_validator(mode="after")
    def _validate_default_value(self) -> Parameter:
        if self.default_value is None:
            return self
        val = self.default_value
        if self.kind == "number":
            if isinstance(val, bool) or not isinstance(val, int | float) or not math.isfinite(float(val)):
                raise ValueError("数值型参数默认值必须为有限数值")
            if abs(val) >= 1_000_000_000:
                raise ValueError("数值型参数默认值超出安全范围")
        else:
            if not isinstance(val, str) or not 1 <= len(val) <= 128:
                raise ValueError("文本或部门型参数默认值必须为 1–128 字非空文本")
            if any(ord(ch) < 32 or ord(ch) == 127 for ch in val):
                raise ValueError("参数默认值不能包含控制字符")
            if re.search(r"[0-9]{7,}|@", val):
                raise ValueError("参数默认值不得嵌入个人信息常量")
        return self


class Position(Strict):
    x: int = Field(ge=-100000, le=100000)
    y: int = Field(ge=-100000, le=100000)


class NodeGroup(Strict):
    """画布节点分组（Q23：仅用于画布整理与折叠展示，不改变执行拓扑与授权）。"""

    id: Key
    label: NodeLabel
    node_ids: list[Key] = Field(default_factory=list, max_length=64)
    color: Annotated[str, Field(pattern=r"^[a-zA-Z0-9#_-]{1,24}$")] | None = None
    collapsed: bool = False


class GraphFields(Strict):
    positions: dict[Key, Position] = Field(default_factory=dict, max_length=64)
    groups: list[NodeGroup] = Field(default_factory=list, max_length=32)
    schema_version: Literal[2]
    edges: list[Edge] = Field(max_length=128)

    @model_validator(mode="before")
    @classmethod
    def limits(cls, value: object) -> object:
        if isinstance(value, dict) and isinstance(nodes := value.get("nodes"), list):
            if len(nodes) > 64:
                raise ValueError("节点数量超过限制")
            for item in nodes:
                if not isinstance(item, dict):
                    continue
                config = item.get("config")
                is_subflow = item.get("type") == "subflow"
                max_depth = 20 if is_subflow else 8
                max_bytes = 65536 if is_subflow else 16384
                level = [config]
                for _ in range(max_depth):
                    level = [
                        child
                        for parent in level
                        if isinstance(parent, (list, dict))
                        for child in (parent.values() if isinstance(parent, dict) else parent)
                    ]
                    if not level:
                        break
                if level or len(to_json(config)) > max_bytes:
                    raise ValueError("节点配置过大或嵌套过深")
        return value


class Plan(GraphFields):
    nodes: list[Node] = Field(min_length=1, max_length=64)

    @property
    def dataset_ids(self) -> set[UUID]:
        return {n.config.dataset_id for n in self.nodes if isinstance(n, DatasetNode)}

    @property
    def sources(self) -> dict[UUID, UUID | None]:
        return {
            n.source_id: (n.config.dataset_id if isinstance(n, DatasetNode) else None)
            for n in self.nodes
            if isinstance(n, SourceNode)
        }


def digest(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


def bind(
    nodes: list[Node], parameters: list[Parameter], values: dict[str, Scalar] | None, *, partial: bool
) -> dict[str, Scalar]:
    names = {p.name for p in parameters}
    used = {n.config.parameter for n in nodes if isinstance(n, FilterNode | SplitNode) and n.config.parameter}
    if (
        len(names) != len(parameters)
        or not used <= names
        or (not partial and used != names)
        or (values is not None and not used <= values.keys() <= names)
    ):
        raise ValueError("配方参数缺失、重复或未使用")
    if values is None:
        return {}
    result = {}
    for p in parameters:
        if p.name not in used:
            continue
        value = values[p.name]
        if p.kind == "number":
            if type(value) not in (float, int):
                raise ValueError("参数应为数值")
        elif not isinstance(value, str) or not 1 <= len(value) <= 128:
            raise ValueError("参数类型无效")
        result[p.name] = value
    return result


@dataclass(frozen=True)
class State:
    view: View
    grouped: bool = False
    small_groups: int = 0
    person_aggregate: bool = False
    # 与输出维度一一对应，父进程按选列、改名前的字段核对主部门及所有附加标签。
    label_sources: tuple[str, ...] = ()
    # 仅父进程接收的非涉人明细样本有原表行数。计算进程始终持有完整输入。
    row_count: int | None = None
    # 仅携带聚合级安全元说明（变更统计、适用条件、样本局限），严禁包含任何原始行值。
    notes: tuple[str, ...] = ()
    # 仅携带高级分析算子的聚合级评估摘要字典（含局限提示），严禁包含任何原始行值。
    evaluation: dict[str, Any] | None = None

    @property
    def hidden(self) -> bool:
        return self.small_groups > 0

    def visible(self, schema_only: bool) -> pl.DataFrame:
        frame = self.view.frame.drop(ROW_DEPARTMENT, strict=False)
        if self.view.person_key:
            public = set(self.view.dimensions) | self.view.measures
            return (
                frame.clear()
                .select([name for name in frame.columns if name in public])
                .with_columns(self.view.label_columns(list(self.view.lookup_labels)))
            )
        if self.hidden:
            return frame.clear() if schema_only else frame.clear(1)
        return frame.clear() if schema_only else frame


def result_rows(frame: pl.DataFrame) -> list[dict[str, Scalar | None]]:
    """日期在计算中保留原类型，响应与事实核对共用同一文本表示。"""
    return frame.with_columns(pl.col(pl.Date, pl.Datetime).cast(pl.String)).to_dicts()


def _query(node: AggregateConfig, view: View) -> str:
    cols = [f'"{g}"' for g in node.groups]
    names = set(node.groups)
    for m in node.measures:
        if m.alias in names or m.alias == "suppressed":
            raise ValueError("输出列名冲突")
        names.add(m.alias)
        if m.op == "distinct_person":
            if not view.person_key or m.column:
                raise ValueError("去重人数需要涉人数据")
            cols.append("count(*)")
        elif m.op == "count" and not m.column and not view.person_key:
            cols.append("count(*)")
        elif m.column in view.measures:
            cols.append(f'{m.op}("{m.column}")')
        else:
            raise ValueError("请选择获批度量")
    return (
        "select "
        + ",".join(cols)
        + " from dataset"
        + (" group by " + ",".join(cols[: len(node.groups)]) if node.groups else "")
    )


def _derived(
    frame: pl.DataFrame,
    grouped: bool,
    small_groups: int,
    dimensions: tuple[str, ...],
    person_aggregate: bool,
    label_sources: tuple[str, ...] | None = None,
    *,
    restricted: bool = False,
    code_allowed: bool,
) -> State:
    if "suppressed" in frame.columns or (person_aggregate and DEPARTMENT_KEY in frame.columns) or frame.width > 64:
        raise ValueError("输出列无效")
    # 分类来自上游授权；数值型部门编号等维度不能因为排序或改名变成度量。
    measures = frozenset(k for k, d in frame.schema.items() if k not in dimensions and d.is_numeric())
    # 汇总、SQL 和 Python 输出不再有可证明的逐行部门归属，禁止再次组合；但受限与代码许可须单调保留。
    return State(
        View(
            "dataset",
            frame,
            measures,
            dimensions,
            None,
            combine_allowed=False,
            cross_source_combine=False,
            code_allowed=code_allowed,
            restricted=restricted,
        ),
        grouped,
        small_groups,
        person_aggregate,
        (dimensions if label_sources is None else label_sources) if person_aggregate else (),
    )


type PythonStep = Callable[[str, pl.DataFrame, list[str], set[str], bool, Limits], pl.DataFrame]

MAX_SUBFLOW_DEPTH = 3
SUBFLOW_INPUT_SENTINEL = "__input__"
_SUBFLOW_FORBIDDEN_TYPES = (SourceNode, OrgMatchNode, LookupNode)

SUBFLOW_ERRORS: dict[bytes, str | None] = {
    b"subflow_depth_exceeded": "steps",
    b"subflow_cycle": "steps",
    b"subflow_invalid_step": "steps",
    b"subflow_column_map": "input_column_map",
    b"code_forbidden": "steps",
}


class SubflowError(ValueError):
    """子流程展开校验或执行错误（携带稳定错误码与字段定位）。"""

    def __init__(
        self,
        code: str,
        field: str | None = "steps",
        message: str | None = None,
        *,
        node_id: str | None = None,
    ) -> None:
        super().__init__(message or code)
        self.code = code
        self.field = field
        self.node_id = node_id


@dataclass(frozen=True, slots=True)
class SubflowLink:
    source: str
    source_port: str
    target_port: str
    ordinal: int


@dataclass(frozen=True, slots=True)
class ExpandedSubflow:
    order: tuple[Node, ...]
    inputs: dict[str, tuple[SubflowLink, ...]]
    sink_id: str
    step_summaries: tuple[str, ...]


_SUBFLOW_NODE_ADAPTER: TypeAdapter[Node] = TypeAdapter(Node)


def expand_subflow_steps(
    node: SubflowNode,
    *,
    depth: int = 1,
    seen_ids: frozenset[UUID] = frozenset(),
) -> ExpandedSubflow:
    """解析并静态展开子流程内部线性或有向步骤，严查嵌套深度、环引用与非法节点。"""
    if depth > MAX_SUBFLOW_DEPTH:
        raise SubflowError("subflow_depth_exceeded", "steps", f"子流程嵌套层级不能超过 {MAX_SUBFLOW_DEPTH} 层")
    if node.config.subflow_id in seen_ids:
        raise SubflowError("subflow_cycle", "steps", "子流程存在循环引用")
    next_seen = seen_ids | {node.config.subflow_id}

    parsed_nodes: dict[str, Node] = {}
    step_order_decl: list[str] = []
    inline_links: dict[str, list[SubflowLink]] = defaultdict(list)
    has_inline_routing = False

    for idx, raw_step in enumerate(node.config.steps):
        if not isinstance(raw_step, dict):
            raise SubflowError("subflow_invalid_step", "steps", "子流程步骤必须为结构化对象")
        step_id = raw_step.get("id")
        step_type = raw_step.get("type")
        step_cfg = raw_step.get("config")
        step_ver = raw_step.get("config_version", 1)
        step_label = raw_step.get("label")
        if (
            not isinstance(step_id, str)
            or not step_id
            or step_id == SUBFLOW_INPUT_SENTINEL
            or not isinstance(step_type, str)
            or not isinstance(step_cfg, dict)
        ):
            raise SubflowError("subflow_invalid_step", "steps", f"子流程第 {idx + 1} 步缺少有效标识、类型或配置")
        if step_id in parsed_nodes:
            raise SubflowError("subflow_invalid_step", "steps", f"子流程步骤标识重复：{step_id}")

        allowed_meta = {"id", "type", "config_version", "config", "label", "source", "source_port", "inputs"}
        if set(raw_step) - allowed_meta:
            raise SubflowError("subflow_invalid_step", "steps", f"子流程步骤包含未声明字段：{step_id}")

        try:
            payload: dict[str, Any] = {
                "type": step_type,
                "id": step_id,
                "config_version": step_ver,
                "config": step_cfg,
            }
            if step_label is not None:
                payload["label"] = step_label
            # 先走 registry.parse 确保未知版本/升级逻辑与单节点一致，再经 Node 联合适配器收窄类型。
            registry.parse(step_type, step_id, step_ver, step_cfg)
            parsed: Node = _SUBFLOW_NODE_ADAPTER.validate_python(payload)
        except ValueError as exc:
            raise SubflowError("subflow_invalid_step", "steps", f"子流程步骤配置无效：{step_id}") from exc

        if isinstance(parsed, _SUBFLOW_FORBIDDEN_TYPES):
            raise SubflowError(
                "subflow_invalid_step",
                "steps",
                "子流程内部不允许嵌入数据来源、查维或经办匹配节点",
            )

        parsed_nodes[step_id] = parsed
        step_order_decl.append(step_id)

        raw_source = raw_step.get("source")
        raw_inputs = raw_step.get("inputs")
        if raw_source is not None and raw_inputs is not None:
            raise SubflowError("subflow_invalid_step", "steps", f"子流程步骤不能同时声明 source 与 inputs：{step_id}")
        if raw_source is not None:
            has_inline_routing = True
            if not isinstance(raw_source, str):
                raise SubflowError("subflow_invalid_step", "steps", f"子流程步骤上游标识无效：{step_id}")
            src_port = raw_step.get("source_port", "output")
            if not isinstance(src_port, str):
                raise SubflowError("subflow_invalid_step", "steps", f"子流程步骤上游端口无效：{step_id}")
            target_port = parsed.info.inputs[0].name
            inline_links[step_id].append(SubflowLink(raw_source, src_port, target_port, 0))
        elif raw_inputs is not None:
            has_inline_routing = True
            if not isinstance(raw_inputs, list) or not raw_inputs:
                raise SubflowError("subflow_invalid_step", "steps", f"子流程步骤 inputs 必须为非空列表：{step_id}")
            for ord_idx, link_raw in enumerate(raw_inputs):
                if isinstance(link_raw, str):
                    inline_links[step_id].append(SubflowLink(link_raw, "output", parsed.info.inputs[0].name, ord_idx))
                elif isinstance(link_raw, dict) and isinstance(link_raw.get("source"), str):
                    src_p = link_raw.get("source_port", "output")
                    tgt_p = link_raw.get("target_port", parsed.info.inputs[0].name)
                    ordinal = link_raw.get("ordinal", ord_idx)
                    if (
                        not isinstance(src_p, str)
                        or not isinstance(tgt_p, str)
                        or type(ordinal) is not int
                        or ordinal < 0
                    ):
                        raise SubflowError("subflow_invalid_step", "steps", f"子流程步骤连线格式无效：{step_id}")
                    inline_links[step_id].append(SubflowLink(link_raw["source"], src_p, tgt_p, ordinal))
                else:
                    raise SubflowError("subflow_invalid_step", "steps", f"子流程步骤连线格式无效：{step_id}")

    incoming: dict[str, list[SubflowLink]] = defaultdict(list)
    if node.config.edges:
        if has_inline_routing:
            raise SubflowError("subflow_invalid_step", "steps", "子流程不能混用顶层 edges 与步骤级 source/inputs")
        for raw_edge in node.config.edges:
            if not isinstance(raw_edge, dict):
                raise SubflowError("subflow_invalid_step", "edges", "子流程连线必须为对象")
            src = raw_edge.get("source")
            tgt = raw_edge.get("target")
            src_port = raw_edge.get("source_port", "output")
            tgt_port = raw_edge.get("target_port", "main")
            ordinal = raw_edge.get("ordinal", 0)
            if (
                not isinstance(src, str)
                or not isinstance(tgt, str)
                or not isinstance(src_port, str)
                or not isinstance(tgt_port, str)
                or type(ordinal) is not int
                or ordinal < 0
            ):
                raise SubflowError("subflow_invalid_step", "edges", "子流程连线字段无效")
            if tgt not in parsed_nodes or (src != SUBFLOW_INPUT_SENTINEL and src not in parsed_nodes):
                raise SubflowError("subflow_invalid_step", "edges", "子流程连线引用了不存在的步骤")
            if src == tgt:
                raise SubflowError("subflow_cycle", "edges", "子流程步骤存在自环")
            incoming[tgt].append(SubflowLink(src, src_port, tgt_port, ordinal))
        uses_explicit_input = any(
            link.source == SUBFLOW_INPUT_SENTINEL for links in incoming.values() for link in links
        )
        if not uses_explicit_input:
            roots = [sid for sid in step_order_decl if not incoming[sid]]
            for root_id in roots:
                root_node = parsed_nodes[root_id]
                if len(root_node.info.inputs) == 1:
                    incoming[root_id].append(
                        SubflowLink(SUBFLOW_INPUT_SENTINEL, "output", root_node.info.inputs[0].name, 0)
                    )
    elif has_inline_routing:
        for sid in step_order_decl:
            links = inline_links[sid]
            if not links:
                if sid == step_order_decl[0] and len(parsed_nodes[sid].info.inputs) == 1:
                    links = [SubflowLink(SUBFLOW_INPUT_SENTINEL, "output", parsed_nodes[sid].info.inputs[0].name, 0)]
                else:
                    raise SubflowError("subflow_invalid_step", "steps", f"子流程步骤缺少上游输入：{sid}")
            for link in links:
                if link.source != SUBFLOW_INPUT_SENTINEL and link.source not in parsed_nodes:
                    raise SubflowError("subflow_invalid_step", "steps", f"子流程步骤引用了不存在的上游：{link.source}")
                if link.source == sid:
                    raise SubflowError("subflow_cycle", "steps", "子流程步骤存在自环")
            incoming[sid] = links
    else:
        prev_id = SUBFLOW_INPUT_SENTINEL
        for sid in step_order_decl:
            step_node = parsed_nodes[sid]
            if len(step_node.info.inputs) != 1 or isinstance(step_node, UnionNode):
                raise SubflowError("subflow_invalid_step", "steps", f"线性子流程步骤必须为单输入节点：{sid}")
            incoming[sid] = [SubflowLink(prev_id, "output", step_node.info.inputs[0].name, 0)]
            prev_id = sid

    # 校验每个步骤的输入端口、序号与合法性
    ordered_inputs: dict[str, tuple[SubflowLink, ...]] = {}
    for sid in step_order_decl:
        step_node = parsed_nodes[sid]
        input_ports = {p.name: p for p in step_node.info.inputs}
        port_order = {p.name: i for i, p in enumerate(step_node.info.inputs)}
        occupied: dict[str, list[int]] = defaultdict(list)
        seen_links: set[tuple[str, str, str]] = set()
        for link in incoming[sid]:
            port_def = input_ports.get(link.target_port)
            if port_def is None:
                raise SubflowError("subflow_invalid_step", "steps", f"子流程步骤输入端口无效：{sid}.{link.target_port}")
            if link.source != SUBFLOW_INPUT_SENTINEL:
                src_node = parsed_nodes[link.source]
                if link.source_port not in {p.name for p in src_node.info.outputs}:
                    raise SubflowError(
                        "subflow_invalid_step", "steps", f"子流程步骤输出端口无效：{link.source}.{link.source_port}"
                    )
            elif link.source_port != "output":
                raise SubflowError("subflow_invalid_step", "steps", "子流程入口仅支持 output 端口")
            sig = (link.source, link.source_port, link.target_port)
            if sig in seen_links:
                raise SubflowError("subflow_invalid_step", "steps", f"子流程存在重复连线：{sid}")
            seen_links.add(sig)
            if not port_def.multiple and occupied[link.target_port]:
                raise SubflowError("subflow_invalid_step", "steps", f"子流程步骤单输入端口被重复连接：{sid}")
            occupied[link.target_port].append(link.ordinal)
        for port_def in step_node.info.inputs:
            indices = occupied[port_def.name]
            if port_def.required and not indices:
                raise SubflowError("subflow_invalid_step", "steps", f"子流程步骤缺少必需输入：{sid}.{port_def.name}")
            if isinstance(step_node, UnionNode) and len(indices) < 2:
                raise SubflowError("subflow_invalid_step", "steps", f"子流程追加合并至少需要两个输入：{sid}")
            if sorted(indices) != list(range(len(indices))):
                raise SubflowError("subflow_invalid_step", "steps", f"子流程步骤输入序号不连续：{sid}.{port_def.name}")
        sorted_links = tuple(sorted(incoming[sid], key=lambda item: (port_order[item.target_port], item.ordinal)))
        ordered_inputs[sid] = sorted_links

    # 拓扑排序并检测环与不可达步骤
    remaining = set(step_order_decl)
    topo: list[Node] = []
    while remaining:
        ready_id = next(
            (
                sid
                for sid in step_order_decl
                if sid in remaining and all(link.source not in remaining for link in ordered_inputs[sid])
            ),
            None,
        )
        if ready_id is None:
            raise SubflowError("subflow_cycle", "steps", "子流程内部步骤存在循环依赖")
        remaining.remove(ready_id)
        topo.append(parsed_nodes[ready_id])

    # 递归校验嵌套子流程的深度与循环引用，并构造可核查展开摘要
    summaries: list[str] = []
    for step_node in topo:
        if isinstance(step_node, SubflowNode):
            nested = expand_subflow_steps(step_node, depth=depth + 1, seen_ids=next_seen)
            summaries.append(
                f"{step_node.id}[子流程:{step_node.config.subflow_name}@v{step_node.config.subflow_version}("
                + " → ".join(nested.step_summaries)
                + ")]"
            )
        else:
            summaries.append(f"{step_node.id}({step_node.type})")

    used_sources = {
        link.source for links in ordered_inputs.values() for link in links if link.source != SUBFLOW_INPUT_SENTINEL
    }
    sinks = [step_node.id for step_node in topo if step_node.id not in used_sources]
    sink_id = sinks[-1] if sinks else topo[-1].id
    return ExpandedSubflow(
        order=tuple(topo),
        inputs=ordered_inputs,
        sink_id=sink_id,
        step_summaries=tuple(summaries),
    )


def summarize_subflow_steps(node: SubflowNode) -> list[str]:
    """返回子流程展开后的步骤核查摘要（仅含步骤标识、类型与嵌套子流程版本，不含任何原始数据）。"""
    try:
        expanded = expand_subflow_steps(node)
        return list(expanded.step_summaries)
    except SubflowError:
        return [
            f"{step.get('id', '?')}({step.get('type', '?')})" for step in node.config.steps if isinstance(step, dict)
        ]


def _apply_subflow_column_map(state: State, mapping: dict[str, str]) -> State:
    if not mapping:
        return state
    v = state.view
    allowed = set(v.dimensions) | v.measures
    if not set(mapping.keys()) <= allowed:
        raise SubflowError("subflow_column_map", "input_column_map", "子流程输入列映射引用了不存在的上游列")
    reserved = {ROW_DEPARTMENT, DEPARTMENT_KEY, DEPARTMENT_MATCH, "suppressed"}
    if v.person_key is not None:
        reserved.add(v.person_key)
        if DEPARTMENT_NAME in mapping or v.person_key in mapping:
            raise SubflowError("subflow_column_map", "input_column_map", "涉人数据不允许改名保护分区列")
    renamed_public = [mapping.get(col, col) for col in v.frame.columns if col not in reserved]
    if len(set(renamed_public)) != len(renamed_public) or set(renamed_public).intersection(reserved):
        raise SubflowError("subflow_column_map", "input_column_map", "子流程输入列映射导致列名冲突")
    new_frame = v.frame.rename(mapping)
    new_dims = tuple(mapping.get(d, d) for d in v.dimensions)
    new_measures = frozenset(mapping.get(m, m) for m in v.measures)
    new_view = replace(v, frame=new_frame, dimensions=new_dims, measures=new_measures)
    return replace(state, view=new_view)


def _enforce_subflow_inheritance(upstream: State, result: State) -> State:
    uv, rv = upstream.view, result.view
    if (rv.person_key is not None or result.person_aggregate) != (
        uv.person_key is not None or upstream.person_aggregate
    ):
        raise SubflowError("subflow_invalid_step", "steps", "子流程禁止改变涉人保护状态")
    if (upstream.person_aggregate and not result.person_aggregate) or (upstream.hidden and not result.hidden):
        raise SubflowError("subflow_invalid_step", "steps", "子流程禁止解除保护汇总或隐藏状态")
    if (
        (uv.restricted and not rv.restricted)
        or (not uv.combine_allowed and rv.combine_allowed)
        or (not uv.cross_source_combine and rv.cross_source_combine)
        or (not uv.code_allowed and rv.code_allowed)
    ):
        raise SubflowError("subflow_invalid_step", "steps", "子流程禁止放宽上游受限、组合或代码授权")
    return result


def execute_subflow(
    node: SubflowNode,
    state: State,
    params: dict[str, Scalar],
    limits: Limits,
    *,
    schema_only: bool = False,
    declarations: dict[str, str] | None = None,
    python_step: PythonStep | None = None,
    depth: int = 1,
    seen_ids: frozenset[UUID] = frozenset(),
    python_collector: list[tuple[PythonNode, State]] | None = None,
) -> State:
    """按展开拓扑执行子流程并严格继承上游来源授权、组合许可、代码许可与涉人保护边界。"""
    expanded = expand_subflow_steps(node, depth=depth, seen_ids=seen_ids)
    mapped_input = _apply_subflow_column_map(state, node.config.input_column_map)
    sub_params = {**params, **node.config.parameter_values}
    inferred_decls = {
        key: ("number" if isinstance(val, int | float) and not isinstance(val, bool) else "dimension")
        for key, val in node.config.parameter_values.items()
    }
    sub_decls = {**(declarations or {}), **inferred_decls}
    next_seen = seen_ids | {node.config.subflow_id}

    needed_ports: dict[str, set[str]] = defaultdict(set)
    for links in expanded.inputs.values():
        for link in links:
            if link.source != SUBFLOW_INPUT_SENTINEL:
                needed_ports[link.source].add(link.source_port)
    needed_ports[expanded.sink_id].add("output")

    step_states: dict[tuple[str, str], State] = {(SUBFLOW_INPUT_SENTINEL, "output"): mapped_input}
    for sub_node in expanded.order:
        links = expanded.inputs[sub_node.id]
        if isinstance(sub_node, JoinNode | UnionNode):
            from app.engine.analytics.combine import combine as combine_states

            in_states = [step_states[link.source, link.source_port] for link in links]
            if any(st.view.person_key is not None or st.person_aggregate for st in in_states):
                raise SubflowError("subflow_invalid_step", "steps", "涉人数据在子流程内禁止关联或追加合并")
            if (
                isinstance(sub_node, JoinNode)
                and sub_node.config.allow_many_to_many
                and not all(st.view.combine_allowed for st in in_states)
            ):
                raise SubflowError("subflow_invalid_step", "steps", "子流程多对多关联缺少组合授权（combine）")
            out_state = combine_states(sub_node, in_states, limits)
            step_states[sub_node.id, "output"] = _enforce_subflow_inheritance(in_states[0], out_state)
            continue

        (link,) = links
        in_state = step_states[link.source, link.source_port]
        if isinstance(sub_node, SqlNode | PythonNode) and not in_state.view.code_allowed:
            raise SubflowError("code_forbidden", "steps", "当前数据来源未授予代码分析权限（code）")
        if isinstance(sub_node, SubflowNode):
            out_state = execute_subflow(
                sub_node,
                in_state,
                sub_params,
                limits,
                schema_only=schema_only,
                declarations=sub_decls,
                python_step=python_step,
                depth=depth + 1,
                seen_ids=next_seen,
                python_collector=python_collector,
            )
            step_states[sub_node.id, "output"] = _enforce_subflow_inheritance(in_state, out_state)
            continue
        if isinstance(sub_node, PythonNode) and python_collector is not None:
            python_collector.append((sub_node, in_state))
        ports_to_run = [p.name for p in sub_node.info.outputs if p.name in needed_ports[sub_node.id]] or [
            sub_node.info.outputs[0].name
        ]
        for out_port in ports_to_run:
            out_state = step(
                sub_node,
                in_state,
                sub_params,
                limits,
                schema_only=schema_only,
                port=out_port,
                declarations=sub_decls,
                python_step=python_step,
            )
            step_states[sub_node.id, out_port] = _enforce_subflow_inheritance(in_state, out_state)

    final_state = step_states[expanded.sink_id, "output"]
    return _enforce_subflow_inheritance(state, final_state)


def _python(node: PythonConfig, v: View, limits: Limits, schema_only: bool, run: PythonStep) -> State:
    groups = node.groups
    measures = set(v.measures)
    names = expressions(node.code, measures, bool(v.person_key))
    small_groups = 0
    # 非涉人 Python 的输出不再证明逐行部门归属，内部编号也不能送入沙箱。
    source = v.frame.drop(ROW_DEPARTMENT, strict=False)
    if v.person_key:
        partition = v.partition(groups)
        if set(names).intersection([*groups, *partition]) or any(source[k].null_count() for k in measures):
            raise ValueError("涉人度量缺失或列名冲突")
        # 与 SQL 共用固定分区和互补保护。小组在进入子进程之前即被拦截。
        if not schema_only:
            sql = f"select {DEPARTMENT_NAME},count(*) from dataset group by {DEPARTMENT_NAME}"
            _, small_groups = aggregate_with_protection(sql, v, limits)
    elif groups or set(names).intersection(v.dimensions):
        raise ValueError("非涉人 Python 节点只接受逐行变换，不能覆盖维度")
    if small_groups or schema_only or (v.person_key and source.is_empty()):
        frame = (
            (source.clear().with_columns(v.label_columns(groups)).select(groups) if v.person_key else source)
            .clear()
            .with_columns([pl.lit(None, dtype=pl.Float64).alias(k) for k in names])
        )
        if small_groups:
            frame = frame.clear(1)
    elif v.person_key:
        # 子进程只接收本次计算的分区序号与获批度量，序号不在表达式白名单内。
        labels = source.select(*partition, DEPARTMENT_NAME).unique().with_row_index("_partition")
        partitions = labels.select(*partition, "_partition")
        inputs = source.join(partitions, on=partition, how="left").select("_partition", *sorted(measures))
        values = run(node.code, inputs, ["_partition"], measures, True, limits)
        frame = labels.join(values, on="_partition", validate="1:1")
        if frame.height != labels.height or frame.height != values.height:
            raise ValueError("Python 输出分区与授权输入不一致")
        frame = v.attach_labels(frame.with_columns(v.label_columns(groups)), groups, hidden=False).select(
            *groups, *names
        )
    else:
        frame = run(node.code, source, groups, measures, False, limits)
    return _derived(
        frame,
        bool(v.person_key),
        small_groups,
        tuple(groups) if v.person_key else v.dimensions,
        bool(v.person_key),
        restricted=v.restricted,
        code_allowed=v.code_allowed,
    )


def step(
    node: Node,
    state: State,
    params: dict[str, Scalar],
    limits: Limits,
    *,
    schema_only: bool = False,
    port: str = "output",
    declarations: dict[str, str] | None = None,
    python_step: PythonStep | None = None,
) -> State:
    v = state.view
    if schema_only and not v.frame.is_empty():
        v = replace(v, frame=v.frame.clear())
        state = replace(state, view=v)
    frame = v.frame
    if port not in {p.name for p in node.info.outputs}:
        raise ValueError("输出端口无效")
    # 隐藏后只允许展示。后续变换仅对空结构推导列，绝不计算占位行的值。
    if state.hidden and (
        isinstance(node, RatioNode | SelectNode | SortNode | FormulaNode)
        or (isinstance(node, WindowStatsNode) and node.config.metric not in PERSON_AGGREGATE_FORBIDDEN_METRICS)
    ):
        empty = replace(state, view=replace(v, frame=frame.clear()), small_groups=0)
        shape = step(node, empty, params, limits, schema_only=True)
        return replace(
            shape, view=replace(shape.view, frame=shape.view.frame.clear(1)), small_groups=state.small_groups
        )
    if isinstance(node, ChartNode):
        chart = node.config
        if v.person_key is not None or not state.grouped:
            raise ValueError("图表只能展示汇总结果")
        if len(set(chart.measures)) != len(chart.measures) or not set(chart.measures) <= v.measures:
            raise ValueError("请选择互不重复的汇总度量")
        if chart.drill_hierarchy and not set(chart.drill_hierarchy) <= set(v.dimensions):
            raise ValueError("多层级下钻维度必须全部来自上游分组维度")
        if chart.chart_type in {"bar", "line", "pie", "table"}:
            if chart.secondary_axis is not None:
                raise ValueError("仅热力矩阵支持第二分类维度")
            if chart.axis not in (v.dimensions or (None,)):
                raise ValueError("图表分类必须使用上游分组维度")
            if chart.chart_type == "pie" and len(chart.measures) != 1:
                raise ValueError("饼图只能展示一个度量")
            return state
        if chart.chart_type == "scatter":
            if chart.secondary_axis is not None:
                raise ValueError("散点图不支持第二分类维度")
            if chart.axis is not None and chart.axis not in v.dimensions:
                raise ValueError("图表分类必须使用上游分组维度")
            if len(chart.measures) < 2:
                raise ValueError("散点图至少需要两个数值度量")
            return state
        if chart.chart_type == "heatmap":
            if chart.secondary_axis is not None:
                if (
                    chart.axis is None
                    or chart.axis not in v.dimensions
                    or chart.secondary_axis not in v.dimensions
                    or chart.secondary_axis == chart.axis
                ):
                    raise ValueError("数值热力矩阵的横纵分类维度必须为不同的上游维度")
                if len(chart.measures) != 1:
                    raise ValueError("双维度数值热力矩阵只能选择一个数值度量")
            else:
                if chart.axis not in (v.dimensions or (None,)):
                    raise ValueError("图表分类必须使用上游分组维度")
                if chart.axis is None and len(chart.measures) < 2:
                    raise ValueError("无维度数值热力矩阵至少需要两个数值度量")
            return state
        if chart.chart_type == "funnel":
            if chart.secondary_axis is not None:
                raise ValueError("漏斗图不支持第二分类维度")
            if chart.axis is None or chart.axis not in v.dimensions:
                raise ValueError("漏斗图必须选择上游阶段维度")
            if len(chart.measures) != 1:
                raise ValueError("漏斗图只能展示一个数值度量")
            return state
        if chart.chart_type in {"boxplot", "kpi"}:
            if chart.secondary_axis is not None:
                raise ValueError("该图表类型不支持第二分类维度")
            if chart.axis is not None and chart.axis not in v.dimensions:
                raise ValueError("图表分类必须使用上游分组维度")
            return state
        raise ValueError("不支持的图表类型")
    if state.hidden and not isinstance(node, OutputNode):
        raise ValueError("已隐藏的结果只能展示")
    if isinstance(node, SourceNode | OutputNode):
        return state
    if isinstance(node, SubflowNode):
        return execute_subflow(
            node,
            state,
            params,
            limits,
            schema_only=schema_only,
            declarations=declarations,
            python_step=python_step,
        )
    if isinstance(node, ProcessingNode):
        if state.person_aggregate:
            raise ValueError("保护汇总结果不允许逐行整理")
        out_view, proc_notes = process_with_notes(node, v, schema_only=schema_only)
        return replace(state, view=out_view, notes=proc_notes)
    if isinstance(node, StandardizeNode):
        if v.person_key is not None or state.person_aggregate:
            raise ValueError("涉人数据在保护汇总前不允许标准化逐行变换")
        cfg = node.config
        allowed_cols = set(v.dimensions) | v.measures
        if cfg.column not in allowed_cols:
            raise ValueError("标准化目标列不存在")
        standardized, stats = apply_standardization_with_stats(
            frame,
            cfg.column,
            cfg.rules,
            output_column=cfg.output_column,
            include_confidence=cfg.include_confidence,
        )
        target_col = cfg.output_column or cfg.column
        dims = list(v.dimensions)
        measures = set(v.measures)
        if target_col in measures:
            measures.remove(target_col)
        if target_col not in dims:
            dims.append(target_col)
        if cfg.include_confidence:
            measures.add(f"{target_col}_confidence")
            dims.append(f"{target_col}_candidates")
        if len(dims) + len(measures) > 64 or "suppressed" in standardized.columns:
            raise ValueError("输出列无效")
        notes = (
            ()
            if schema_only
            else (
                f"规则变更统计：共处理 {stats.total_rows} 行（非空 {stats.non_null_rows} 行），"
                f"变更 {stats.changed_rows} 行（{stats.change_ratio * 100:.1f}%），未命中 {stats.unmatched_rows} 行",
            )
        )
        return replace(
            state,
            view=replace(v, frame=standardized, dimensions=tuple(dims), measures=frozenset(measures)),
            notes=notes,
        )
    if isinstance(node, WindowStatsNode):
        out = apply_window_stats(
            node.config,
            v,
            person_aggregate=state.person_aggregate,
            grouped=state.grouped,
            schema_only=schema_only,
        )
        return State(
            out.view,
            grouped=out.grouped,
            small_groups=state.small_groups,
            person_aggregate=state.person_aggregate,
            label_sources=state.label_sources,
            notes=out.notes,
        )
    if isinstance(node, AdvancedStatsNode):
        adv_out = apply_advanced_stats(
            node,
            v,
            person_aggregate=state.person_aggregate,
            schema_only=schema_only,
        )
        return State(
            adv_out.view,
            grouped=adv_out.grouped,
            small_groups=state.small_groups,
            person_aggregate=state.person_aggregate,
            label_sources=state.label_sources,
            notes=adv_out.notes,
            evaluation=adv_out.evaluation,
        )
    if isinstance(node, MlNode):
        ml_out = apply_ml_op(
            node,
            v,
            person_aggregate=state.person_aggregate,
            grouped=state.grouped,
            schema_only=schema_only,
        )
        return State(
            ml_out.view,
            grouped=ml_out.grouped,
            small_groups=state.small_groups,
            person_aggregate=state.person_aggregate,
            label_sources=state.label_sources,
            notes=ml_out.notes,
            evaluation=ml_out.evaluation,
        )
    if isinstance(node, FormulaNode):
        if v.person_key is not None or (state.person_aggregate and not state.grouped):
            raise ValueError("涉人公式须先按部门保护汇总")
        return replace(
            state, view=derive(v, node.config.expression, node.config.alias, protected=state.person_aggregate)
        )
    if isinstance(node, FilterNode | SplitNode):
        condition = node.config
        if condition.column not in frame.columns:
            raise ValueError("筛选列或参数无效")
        if v.person_key or state.person_aggregate:
            raise ValueError("涉人数据不允许筛选")
        dtype = frame.schema[condition.column]

        def _validate_single_literal(literal: Scalar, *, op_name: str) -> tuple[pl.Expr, object]:
            expr_col = pl.col(condition.column)
            if isinstance(literal, bool):
                if dtype != pl.Boolean or op_name not in {"eq", "ne", "in", "not_in"}:
                    raise ValueError("筛选值与列类型不匹配")
                return expr_col, literal
            if isinstance(literal, int | float):
                if not math.isfinite(float(literal)):
                    raise ValueError("筛选值无效")
                if abs(literal) >= 1_000_000_000:
                    raise ValueError("长数字条件须使用运行时参数")
                if not dtype.is_numeric():
                    raise ValueError("筛选值与列类型不匹配")
                return expr_col, literal
            if isinstance(literal, str):
                # 内部部门域表（含内置部门与旧部门域映射表）继续禁止字面值文本常量，防止跨范围泄露部门名称。
                if v.scope_kind == "department_domain":
                    raise ValueError("文本条件须使用运行时参数")
                if not literal or len(literal) > 128 or any(ord(ch) < 32 or ord(ch) == 127 for ch in literal):
                    raise ValueError("文本筛选值无效")
                if re.search(r"[0-9]{7,}|@", literal):
                    raise ValueError("文本筛选值不得包含个人信息常量")
                if dtype == pl.String:
                    return expr_col, literal
                if dtype == pl.Date or isinstance(dtype, pl.Datetime):
                    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", literal):
                        raise ValueError("筛选值与列类型不匹配")
                    try:
                        parsed_date = date.fromisoformat(literal)
                    except ValueError as exc:
                        raise ValueError("筛选值与列类型不匹配") from exc
                    if isinstance(dtype, pl.Datetime):
                        expr_col = expr_col.dt.date()
                    return expr_col, parsed_date
                raise ValueError("筛选值与列类型不匹配")
            raise ValueError("筛选值类型不支持")

        if condition.op in {"in", "not_in"}:
            if not condition.values or condition.parameter is not None or condition.value is not None:
                raise ValueError("筛选列或参数无效")
            lit_expr_col = pl.col(condition.column)
            parsed_values: list[object] = []
            for raw_item in condition.values:
                lit_expr_col, parsed_val = _validate_single_literal(raw_item, op_name=condition.op)
                parsed_values.append(parsed_val)
            if schema_only:
                return state
            if dtype.is_float():
                in_match = lit_expr_col.is_not_null() & lit_expr_col.is_not_nan() & lit_expr_col.is_in(parsed_values)
                predicate = (
                    in_match.fill_null(False)
                    if condition.op == "in"
                    else (
                        lit_expr_col.is_not_null() & (lit_expr_col.is_nan() | ~lit_expr_col.is_in(parsed_values))
                    ).fill_null(False)
                )
            else:
                in_match = lit_expr_col.is_not_null() & lit_expr_col.is_in(parsed_values)
                predicate = (
                    in_match.fill_null(False)
                    if condition.op == "in"
                    else (lit_expr_col.is_not_null() & ~lit_expr_col.is_in(parsed_values)).fill_null(False)
                )
            filtered = frame.lazy().filter(~predicate if port == "unmatched" else predicate).collect()
            return replace(state, view=replace(v, frame=filtered))

        if (condition.parameter is None) == (condition.value is None):
            raise ValueError("筛选列或参数无效")
        if condition.parameter is not None:
            if schema_only:
                kind = (declarations or {}).get(condition.parameter)
                if not (
                    dtype.is_numeric()
                    if kind == "number"
                    else kind in {"department", "dimension"} and dtype == pl.String
                ):
                    raise ValueError("参数声明与筛选列类型不匹配")
                return state
            value = params[condition.parameter]
            predicate = _OPS[condition.op](pl.col(condition.column), pl.lit(value)).fill_null(False)
            filtered = frame.lazy().filter(~predicate if port == "unmatched" else predicate).collect()
            return replace(state, view=replace(v, frame=filtered))

        # 字面值条件在结构推导（schema_only）与正式执行阶段共用同一套安全与类型边界校验。
        literal = condition.value
        assert literal is not None
        lit_expr_col, lit_value = _validate_single_literal(literal, op_name=condition.op)
        if schema_only:
            return state
        predicate = _OPS[condition.op](lit_expr_col, pl.lit(lit_value)).fill_null(False)
        filtered = frame.lazy().filter(~predicate if port == "unmatched" else predicate).collect()
        return replace(state, view=replace(v, frame=filtered))
    if isinstance(node, SqlNode | PythonNode | AggregateNode):
        if isinstance(node, SqlNode | PythonNode) and not v.code_allowed:
            raise ValueError("当前数据来源未授予代码分析权限（code）")
        if state.person_aggregate:
            raise ValueError("不能再次汇总已保护的统计")
        if isinstance(node, PythonNode):
            return _python(node.config, v, limits, schema_only, python_step or compute)
        result, small_groups = aggregate_with_protection(
            node.config.sql if isinstance(node, SqlNode) else _query(node.config, v), v, limits
        )
        frame = result.drop("suppressed")
        if isinstance(node, AggregateNode):
            dimensions = tuple(node.config.groups)
            frame = frame.rename({f"metric_{i}": m.alias for i, m in enumerate(node.config.measures)})
        elif v.lookup is not None:
            # 未选的同名查维标签不能把 SQL 生成的 metric_0 等度量变成维度。
            dimensions = tuple(frame.columns[: frame.columns.index("metric_0")])
        else:
            dimensions = tuple(g for g in v.dimensions if g in frame.columns)
        return _derived(
            frame,
            True,
            small_groups,
            dimensions,
            bool(v.person_key),
            restricted=v.restricted,
            code_allowed=v.code_allowed,
        )
    if v.person_key:
        raise ValueError("涉人数据须先汇总")
    dimensions = v.dimensions
    label_sources = state.label_sources
    if isinstance(node, RatioNode):
        ratio = node.config
        if not state.grouped or not {ratio.numerator, ratio.denominator} <= v.measures or ratio.alias in frame.columns:
            raise ValueError("比值需要两个汇总数值列")
        frame = frame.with_columns(
            pl.when(pl.col(ratio.denominator) != 0)
            .then(pl.col(ratio.numerator) / pl.col(ratio.denominator))
            .alias(ratio.alias)
        )
    elif isinstance(node, SelectNode):
        columns = node.config.columns
        if not columns.keys() <= set(frame.columns):
            raise ValueError("选列不存在")
        dimensions = tuple(columns[g] for g in v.dimensions if g in columns)
        if state.person_aggregate:
            label_sources = tuple(
                name for field, name in zip(v.dimensions, label_sources, strict=True) if field in columns
            )
        expressions = [pl.col(k).alias(alias) for k, alias in columns.items()]
        if ROW_DEPARTMENT in frame.columns:
            expressions.append(pl.col(ROW_DEPARTMENT))
        frame = frame.select(expressions)
    elif isinstance(node, SortNode):
        frame = frame.sort(node.config.column, descending=node.config.descending)
    else:
        raise ValueError("节点没有受检算子")
    if v.department_identity == ROW_DEPARTMENT:
        if frame.width > 65 or "suppressed" in frame.columns:
            raise ValueError("输出列无效")
        return replace(
            state,
            view=replace(
                v,
                frame=frame,
                dimensions=dimensions,
                measures=frozenset(frame.columns) - set(dimensions) - {ROW_DEPARTMENT},
            ),
        )
    return _derived(
        frame,
        state.grouped,
        state.small_groups,
        dimensions,
        state.person_aggregate,
        label_sources,
        restricted=v.restricted,
        code_allowed=v.code_allowed,
    )
