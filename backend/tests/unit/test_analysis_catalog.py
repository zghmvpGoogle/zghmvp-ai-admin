"""按实际注册表构造含所有节点的问答投影，防止仅通过空图目录测试。"""

from unittest.mock import AsyncMock

from app.ai.analysis import DESCRIBE, AnalysisTurn, Catalog, parse_question
from app.engine.analytics.nodes import registry


def test_chat_describes_graph_with_every_registered_node() -> None:
    kinds = tuple(spec.type for spec in registry.specs(manage=True, author=True))
    nodes = {f"N{i}": kind for i, kind in enumerate(kinds, 1)}
    edges = tuple((f"N{i}", f"N{i + 1}") for i in range(1, len(nodes)))
    catalog = Catalog.model_validate({"datasets": (), "types": kinds, "nodes": nodes, "edges": edges})
    intent, _ = parse_question("解释当前画布结构")
    turn = AnalysisTurn(intent, catalog, None, AsyncMock(), retry_limit=0)
    turn.assemble("v3")
    turn.returned.add(DESCRIBE)
    request, _, _ = turn.assemble("v3")
    answer = turn.answer(turn.validate_output("graph"))
    for code, kind in nodes.items():
        assert f"{code}（" in answer
        assert f'"{code}":"{kind}"' in str(request)
    for source, target in edges:
        assert f"{source} → {target}" in answer
