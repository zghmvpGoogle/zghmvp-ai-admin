"""将父进程核准的端口转成同一次运行的结果和统计事实，不单独提供 AI 工具。"""

from app.engine.analytics.facts import RunFacts
from app.engine.analytics.graph import Address, PlanGraph
from app.engine.analytics.isolation import LimitExceeded
from app.engine.analytics.nodes import ChartNode, Node
from app.engine.analytics.plan import State, result_rows
from app.engine.analytics.sandbox import Limits
from app.modules.analysis.node_evidence import EvidenceContext, build_node_evidence
from app.modules.analysis.schemas import AnalysisResult, NodeResult
from app.modules.analysis.stream import RunStream


class PortResults:
    def __init__(
        self,
        graph: PlanGraph,
        limits: Limits,
        *,
        schema_only: bool,
        stream: RunStream | None,
        evidence_context: EvidenceContext | None = None,
        cached_addresses: frozenset[Address] = frozenset(),
    ) -> None:
        self.graph = graph
        self.limits = limits
        self.stream = stream
        self._evidence_context = evidence_context
        self._cached_addresses = cached_addresses
        self._output_counts: dict[Address, int] = {}
        self.facts = None if schema_only else RunFacts(graph, limits.threshold)
        self.remaining = limits.output_bytes
        self.nodes: dict[Address, NodeResult] = {}
        self.states: dict[Address, State] = {}

    def capture(self, node: Node, port: str, state: State) -> None:
        schema_only = self.facts is None
        visible = state.visible(schema_only)
        if visible.height > self.limits.max_rows:
            raise LimitExceeded("分析结果超过行数上限")
        insight = self.facts.capture(node, port, state) if self.facts else None
        if isinstance(node, ChartNode) and self.facts:
            visible = self.facts.chart_data(node.id, port, visible.clear())
        count = state.row_count
        columns = {k: str(v) for k, v in visible.schema.items()}
        node_ev = (
            build_node_evidence(
                graph=self.graph,
                node=node,
                port=port,
                state=state,
                output_columns=list(columns),
                display_row_count=visible.height,
                limits=self.limits,
                upstream_counts=self._output_counts,
                context=self._evidence_context,
            )
            if self._evidence_context is not None
            else None
        )
        if not schema_only and state.view.person_key is None and not state.hidden:
            self._output_counts[(node.id, port)] = count if count is not None else visible.height
        if not schema_only:
            self.states[node.id, port] = state
        result = NodeResult(
            node_evidence=node_ev,
            insight=insight,
            evaluation=None if schema_only else state.evaluation,
            node_id=node.id,
            port=port,
            columns=columns,
            rows=result_rows(visible),
            row_count=count,
            truncated=count > visible.height if count is not None else None,
            suppressed=state.hidden and not schema_only,
            small_groups=0 if schema_only else state.small_groups,
            min_group_size=self.limits.threshold,
            dimensions=list(state.view.dimensions),
            schema_only=schema_only or state.view.person_key is not None,
            protected_display="—" if state.hidden and not schema_only else None,
            cache_hit=(not schema_only) and ((node.id, port) in self._cached_addresses),
        )
        if self.stream:
            self.stream.stage(result, self.limits.output_bytes)
        else:
            # Arrow 中的列名只占一次，逐行 JSON 还需按实际字节计量。
            self.remaining -= len(result.model_dump_json().encode())
            if self.remaining < 0:
                raise LimitExceeded("分析响应超过字节上限")
        self.nodes[node.id, port] = result

    def result(self) -> AnalysisResult:
        # 查维复核可晚于旁支完成，最终按拓扑顺序交付。
        nodes = [
            self.nodes[n.id, p.name] for n in self.graph.order for p in n.info.outputs if (n.id, p.name) in self.nodes
        ]
        result = AnalysisResult(nodes=nodes)
        result._facts = self.facts
        result._states = self.states
        return result
