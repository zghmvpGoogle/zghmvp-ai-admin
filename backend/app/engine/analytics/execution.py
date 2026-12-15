"""一次授权取数内的端口状态。实例不跨快照、请求或执行模式共享。"""

import json
from uuid import UUID, uuid4

import polars as pl

from app.engine.analytics.graph import Address, PlanGraph
from app.engine.analytics.nodes import ExcelNode, Node, Scalar
from app.engine.analytics.plan import Parameter, Plan, State, digest
from app.engine.analytics.sandbox import View


def _hash(value: object) -> str:
    return digest(json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False))


def lineage(plan: Plan, parameters: list[Parameter], target: str) -> str:
    """代码许可绑定上游节点、列序、连线端口和参数声明，忽略位置与旁支。"""
    graph = PlanGraph(plan, target)
    if graph.issues:
        raise ValueError("无法核对代码输入")
    return _hash(
        [
            sorted((p.name, p.kind) for p in parameters),
            sorted(
                (
                    n.id,
                    n.model_dump_json(exclude={"label"}),
                    [(e.source, e.source_port, e.target_port, e.ordinal) for e in graph.inputs[n.id]],
                )
                for n in graph.order
            ),
        ]
    )


def node_upstream_plan_sha256(
    plan: Plan,
    parameters: list[Parameter],
    node_id: str,
    port: str | None = None,
    *,
    values: dict[str, Scalar] | None = None,
) -> str:
    """计算目标节点指定端口上游子图的规范 SHA-256（供增量节点缓存键使用，支持多端口节点如 split）。"""
    graph = PlanGraph(plan, node_id)
    if graph.issues:
        raise ValueError("无法计算上游子图摘要：计划结构无效")
    target_node = next((n for n in graph.order if n.id == node_id), None)
    if target_node is None or not target_node.info.outputs:
        raise ValueError("目标节点或输出端口无效")
    available_ports = [p.name for p in target_node.info.outputs]
    resolved_port = port if port is not None else ("output" if "output" in available_ports else available_ports[0])
    if resolved_port not in available_ports:
        raise ValueError("目标节点或输出端口无效")
    return _hash(
        [
            resolved_port,
            sorted((p.name, p.kind) for p in parameters),
            sorted((k, v) for k, v in (values or {}).items()),
            sorted(
                (
                    n.id,
                    n.model_dump_json(exclude={"label"}),
                    [(e.source, e.source_port, e.target_port, e.ordinal) for e in graph.inputs[n.id]],
                )
                for n in graph.order
            ),
        ]
    )


class Execution:
    def __init__(
        self,
        *,
        tenant: UUID,
        account: UUID,
        employee: UUID,
        policy: int,
        config: tuple[int, int | None],
        dataset_versions: dict[UUID, int],
        views: dict[UUID, View],
        values: dict[str, Scalar],
        threshold: int,
        mode: str,
        other_sources: dict[UUID, bool] | None = None,
        org_lookups: dict[str, pl.DataFrame] | None = None,
    ) -> None:
        # 预览旁支没有实际输入，仍绑定各自的版本及涉人标记。
        other = other_sources or {}
        if not views or views.keys() & other.keys() or views.keys() | other.keys() != dataset_versions.keys():
            raise ValueError("执行输入与数据集版本不一致")
        # 快照限定本轮全部授权输入，端口顺序由下方各节点的输入指纹绑定。
        self.scope = _hash(
            [
                str(tenant),
                str(account),
                str(employee),
                policy,
                config,
                [
                    (
                        str(identifier),
                        dataset_versions[identifier],
                        [(k, str(v)) for k, v in view.frame.schema.items()],
                        sorted(view.measures),
                        view.dimensions,
                        view.person_key,
                        view.department_identity,
                        view.scope_kind,
                        view.combine_allowed,
                        view.cross_source_combine,
                        view.code_allowed,
                        view.restricted,
                    )
                    for identifier, view in sorted(views.items())
                ],
                [(str(k), dataset_versions[k], personal) for k, personal in sorted(other.items())],
                [
                    (node_id, [(k, str(t)) for k, t in frame.schema.items()], frame.height)
                    for node_id, frame in sorted((org_lookups or {}).items())
                ],
                str(uuid4()),
                _hash(sorted(values.items())),
                threshold,
                mode,
            ]
        )


class PortCache:
    """只在作业进程中保存实际数据。父进程仅传本次执行的摘要。"""

    def __init__(self, scope: str) -> None:
        self.scope = scope
        self.keys: dict[Address, str] = {}
        self.states: dict[str, State] = {}

    def key(self, graph: PlanGraph, node: Node, port: str) -> str:
        inputs = [
            (e.target_port, e.ordinal, e.source_port, self.keys[e.source, e.source_port]) for e in graph.inputs[node.id]
        ]
        # Pydantic 将省略的默认值规范化。选列映射的顺序决定输出次序，不能按键排序。
        source = node.id if isinstance(node, ExcelNode) else None
        key = _hash([self.scope, node.type, source, node.config_version, node.config.model_dump_json(), inputs, port])
        self.keys[node.id, port] = key
        return key
