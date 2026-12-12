"""一次授权取数内的端口状态。实例不跨快照、请求或执行模式共享。"""

import json
from uuid import UUID, uuid4

from app.engine.analytics.graph import Address, PlanGraph
from app.engine.analytics.nodes import Node, Scalar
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
                    n.model_dump_json(),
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
        datasets: dict[UUID, tuple[int, View]],
        values: dict[str, Scalar],
        threshold: int,
        mode: str,
    ) -> None:
        # 此次裁剪输入由唯一快照标识绑定。相同列结构不意味着数据相同。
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
                        version,
                        [(k, str(v)) for k, v in view.frame.schema.items()],
                        sorted(view.measures),
                        view.dimensions,
                    )
                    for identifier, (version, view) in sorted(datasets.items())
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
        key = _hash([self.scope, node.type, node.config_version, node.config.model_dump_json(), inputs, port])
        self.keys[node.id, port] = key
        return key
