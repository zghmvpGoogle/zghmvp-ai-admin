"""结构校验不依赖运行行，执行复用只在本轮有效。"""

import io
from unittest.mock import patch
from uuid import uuid4

import polars as pl

from app.engine.analytics.execution import Execution, PortCache
from app.engine.analytics.graph import PlanGraph
from app.engine.analytics.isolated_plan import Checked, execute
from app.engine.analytics.isolation import Pipe
from app.engine.analytics.nodes import ConditionConfig, SqlNode
from app.engine.analytics.plan import Parameter, Plan, step
from app.engine.analytics.registry import _schema
from tests.unit.test_analysis_graph import OUT, PUBLIC, ROOT, SPLIT, link
from tests.unit.test_analysis_plan import AGG, LIMITS, PY, SQL, source


def test_schema_ignores_values_and_does_not_enter_python_or_count_partitions() -> None:
    state = source(5)
    with (
        patch("app.engine.analytics.plan.compute", side_effect=AssertionError("不得调用 Python")),
        patch("app.engine.analytics.plan.aggregate_with_protection", side_effect=AssertionError("不得计数")),
    ):
        assert step(PY, state, {}, LIMITS, schema_only=True).view.frame.is_empty()
    with patch("app.engine.analytics.sandbox._partition_counts", side_effect=AssertionError("不得计算分区")):
        for node in (AGG, SQL):
            shape = step(node, state, {}, LIMITS, schema_only=True)
            assert shape.view.frame.is_empty()
            assert not shape.hidden
    split = SPLIT.model_copy(update={"config": ConditionConfig(column="score", parameter="minimum")})
    graph = PlanGraph(Plan(schema_version=2, nodes=[ROOT, split], edges=[link("root", "split")]))
    graph.validate({ROOT.config.dataset_id: PUBLIC}, [Parameter(name="minimum", kind="dimension")], None, LIMITS)
    assert graph.issues[0].code == "invalid_config"
    graph.validate({ROOT.config.dataset_id: PUBLIC}, [Parameter(name="minimum", kind="number")], None, LIMITS)
    assert not graph.issues
    assert not graph.params
    assert graph.states["split", "matched"].shape.view.frame.schema["score"] == pl.Int64


def test_cached_catalogue_is_private() -> None:
    _schema(SqlNode)["properties"].clear()
    assert "sql" in _schema(SqlNode)["properties"]


def test_port_reuse_never_crosses_executions() -> None:
    other = OUT.model_copy(update={"id": "second"})
    edges = [link("root", "split"), link("split", "out", "matched"), link("split", "second", "matched")]
    plan = Plan(schema_version=2, nodes=[ROOT, SPLIT, OUT, other], edges=edges)
    tenant, account, employee = uuid4(), uuid4(), uuid4()
    scopes: set[str] = set()
    for _ in range(2):
        execution = Execution(
            tenant=tenant,
            account=account,
            employee=employee,
            policy=1,
            config=(1, 2),
            dataset_versions={ROOT.config.dataset_id: 1},
            views={ROOT.config.dataset_id: PUBLIC},
            values={},
            threshold=LIMITS.threshold,
            mode="run",
        )
        scopes.add(execution.scope)
        cache = PortCache(execution.scope)
        assert not cache.states
        request = Checked(
            plan=plan, target=None, port=None, params={}, scope=execution.scope, limits=LIMITS, sources={}
        )
        with patch("app.engine.analytics.isolated_plan.step", wraps=step) as apply:
            execute(request, {ROOT.config.dataset_id: PUBLIC}, Pipe(io.BytesIO(), io.BytesIO(), 0, 100000), cache)
        assert apply.call_count == 3
        assert cache.keys["split", "matched"] != cache.keys["split", "unmatched"]
        assert cache.keys["out", "output"] == cache.keys["second", "output"]
        assert cache.states[cache.keys["out", "output"]].visible(False).to_dicts() == [{"score": 2}]
    assert len(scopes) == 2
