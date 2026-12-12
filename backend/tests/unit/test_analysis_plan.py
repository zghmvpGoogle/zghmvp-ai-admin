"""画布编译、保护传播和受限 Python 边界。"""

from dataclasses import replace
from uuid import uuid4

import polars as pl
import pytest

from app.ai.egress import EGRESS_WHITELIST
from app.db.ai_enums import AiScene
from app.engine.analytics.plan import (
    AggregateNode,
    DatasetNode,
    Edge,
    FilterNode,
    Measure,
    OutputNode,
    Plan,
    PythonNode,
    RatioNode,
    SelectNode,
    SortNode,
    SqlNode,
    State,
    step,
)
from app.engine.analytics.python_sandbox import compute
from app.engine.analytics.sandbox import Limits, View

LIMITS = Limits(5, 256, 1, 5, 100)
GROUPS = ["department_name", "metric_code"]
MONTH = FilterNode(type="filter", id="month", column="assessment_month", value="2026-12")
AGG = AggregateNode(
    type="aggregate",
    id="agg",
    groups=GROUPS,
    measures=[Measure(op="sum", column="score", alias="total"), Measure(op="distinct_person", alias="people")],
    display="pivot",
)
PY = PythonNode(
    type="python",
    id="python",
    groups=GROUPS,
    code='def compute(group_df): return {"average": group_df["score"].mean()}',
    code_source="user",
)
SQL = SqlNode(
    type="sql",
    id="sql",
    sql="select department_name, metric_code, avg(score) from dataset group by department_name, metric_code",
)


def source(n: int) -> State:
    size = n + 5
    frame = pl.DataFrame(
        {
            "person": list(range(size)) * 2 + [42],
            "department_name": (["甲"] * n + ["乙"] * 5) * 2 + ["甲"],
            "metric_code": ["m"] * (size * 2 + 1),
            "assessment_month": ["2026-12"] * (size * 2) + ["2026-11"],
            "score": [10] * size * 2 + [99],
        }
    )
    return State(View("dataset", frame, frozenset({"score"}), tuple(GROUPS), "person", True))


def test_count_small_partitions_without_disclosing_values() -> None:
    limits = Limits(6, 256, 1, 5, 100)
    state = step(MONTH, source(4), {}, limits)
    for node in (AGG, PY, SQL):
        protected = step(node, state, {}, limits)
        assert protected.small_groups == 2
        assert protected.visible(False).drop_nulls().is_empty()
        assert step(OutputNode(type="output", id="out"), protected, {}, limits).small_groups == 2


def test_branch_and_schema() -> None:
    root = DatasetNode(type="dataset", id="root", dataset_id=uuid4())
    nodes = [root, MONTH, AGG, PY, SQL]
    edges = [Edge(source="root", target="month"), *[Edge(source="month", target=k) for k in ("agg", "sql", "python")]]
    plan = Plan(nodes=nodes, edges=edges)
    assert plan.ordered("python") == [root, MONTH, PY]
    assert plan.ordered(None) == nodes
    for bad in [
        edges[:-1],
        [*edges, Edge(source="sql", target="agg")],
        [Edge(source="agg", target="month"), *edges[1:]],
    ]:
        with pytest.raises(ValueError, match=r"孤立|环"):
            Plan(nodes=nodes, edges=bad)
    with pytest.raises(ValueError, match="入口"):
        Plan(nodes=[root, root.model_copy(update={"id": "other"})], edges=[Edge(source="root", target="other")])
    before = step(MONTH, source(5), {}, LIMITS)
    assert before.visible(False).columns == [*GROUPS, "assessment_month", "score"]
    assert before.visible(False).height == 0
    for node in (AGG, PY, SQL):
        with pytest.raises(ValueError, match="分析"):
            step(node, source(5), {}, LIMITS)
        assert step(node, before, {}, LIMITS, schema_only=True).visible(True).height == 0
    with pytest.raises(ValueError, match="分析"):
        step(AGG.model_copy(update={"groups": ["department_name"]}), before, {}, LIMITS)


@pytest.mark.parametrize("n", [4, 5])
def test_protected_branch(n: int) -> None:
    state = step(MONTH, source(n), {}, LIMITS)
    for node in (AGG, PY, SQL):
        result = step(node, state, {}, LIMITS)
        assert result.hidden == (n < 5)
        assert result.small_groups == int(n < 5)
        if n < 5:
            assert result.visible(False).drop_nulls().height == 0
        else:
            assert result.visible(False).height == 2
    state = step(AGG, state, {}, LIMITS)
    for transform in [
        RatioNode(type="post_calc", id="ratio", numerator="total", denominator="people", alias="average"),
        SelectNode(type="select_rename", id="cols", columns={"average": "per_person"}),
        SortNode(type="sort", id="sort", column="per_person"),
        OutputNode(type="output", id="out"),
    ]:
        state = step(transform, state, {}, LIMITS)
    assert state.hidden == (n < 5)
    assert state.visible(False)["per_person"].to_list() == ([None] if n < 5 else [20, 20])


@pytest.mark.parametrize(
    "expr",
    [
        'open("x","w")',
        'open("x").read()',
        '__import__("socket").socket().connect(())',
        'os.system("x")',
        'pathlib.Path("x").read_text()',
        'io.open("x")',
        'ctypes.CDLL("x")',
        'importlib.import_module("os")',
        "subprocess.run([])",
        'pl.read_csv("x")',
        "df.__class__",
        'df["score"]',
        'df["score"][0]',
        'df["score"].to_list()',
        "[1,2]",
        '{"name":"张三"}',
        'df["person"].sum()',
    ],
)
def test_reject_python_capabilities(expr: str) -> None:
    with pytest.raises(ValueError, match="Python"):
        step(
            PY.model_copy(update={"code": f"def compute(df): return {expr}"}),
            step(MONTH, source(5), {}, LIMITS),
            {},
            LIMITS,
        )


def test_resource_limits() -> None:
    for limits, error in [
        (replace(LIMITS, timeout_seconds=1e-8), TimeoutError),
        (replace(LIMITS, memory_mb=1), ValueError),
        (replace(LIMITS, max_rows=1), ValueError),
    ]:
        with pytest.raises(error):
            compute(
                'def compute(df): return df["score"]*2', pl.DataFrame({"score": [1, 2]}), [], {"score"}, False, limits
            )


def test_assistant_keys() -> None:
    assert not EGRESS_WHITELIST[AiScene.ASSISTANT_CHAT].intersection(
        {"employee_label", "rank", "department_rank", "total_score"}
    )


def test_numeric_dimension_preserved() -> None:
    state = State(
        View("dataset", pl.DataFrame({"dept": [1, 2], "amount": [10, 20]}), frozenset({"amount"}), ("dept",), None)
    )
    renamed = step(
        SelectNode(type="select_rename", id="selected", columns={"dept": "region", "amount": "sales"}),
        state,
        {},
        LIMITS,
    )
    ordered = step(SortNode(type="sort", id="sorted", column="sales"), renamed, {}, LIMITS)
    assert ordered.view.dimensions == ("region",)
    assert ordered.view.measures == {"sales"}
    with pytest.raises(ValueError, match="分析"):
        step(SqlNode(type="sql", id="sql", sql="select avg(region) from dataset"), ordered, {}, LIMITS)


def test_forbidden_constants_and_imports() -> None:
    with pytest.raises(ValueError, match="单月"):
        step(FilterNode(id="name", type="filter", column="department_name", value="张三"), source(5), {}, LIMITS)
    for module in ("os", "socket", "pathlib", "ctypes", "builtins", "importlib", "io", "subprocess"):
        with pytest.raises(ValueError, match="Python"):
            compute(f"import {module}\ndef compute(df): return 1", pl.DataFrame(), [], set(), True, LIMITS)
