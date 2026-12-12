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
GROUPS = ["department_name"]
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
    sql="select department_name, avg(score) from dataset group by department_name",
)


def source(n: int) -> State:
    size = n + 5
    frame = pl.DataFrame(
        {
            "person": list(range(size)) * 2,
            "department_name": (["甲"] * n + ["乙"] * 5) * 2,
            "score": [10] * size * 2,
        }
    )
    return State(View("dataset", frame, frozenset({"score"}), tuple(GROUPS), "person"))


def test_count_small_partitions_without_disclosing_values() -> None:
    limits = Limits(6, 256, 1, 5, 100)
    state = source(4)
    for node in (AGG, PY, SQL):
        protected = step(node, state, {}, limits)
        assert protected.small_groups == 2
        assert protected.visible(False).drop_nulls().is_empty()
        assert step(OutputNode(type="output", id="out"), protected, {}, limits).small_groups == 2


def test_branch_and_schema() -> None:
    root = DatasetNode(type="dataset", id="root", dataset_id=uuid4())
    nodes = [root, AGG, PY, SQL]
    edges = [Edge(source="root", target=k) for k in ("agg", "sql", "python")]
    plan = Plan(nodes=nodes, edges=edges)
    assert plan.ordered("python") == [root, PY]
    assert plan.ordered(None) == nodes
    for bad in [
        edges[:-1],
        [*edges, Edge(source="sql", target="agg")],
        [Edge(source="agg", target="agg"), *edges[1:]],
    ]:
        with pytest.raises(ValueError, match=r"孤立|环"):
            Plan(nodes=nodes, edges=bad)
    with pytest.raises(ValueError, match="入口"):
        Plan(nodes=[root, root.model_copy(update={"id": "other"})], edges=[Edge(source="root", target="other")])
    before = source(5)
    assert before.visible(False).columns == [*GROUPS, "score"]
    assert before.visible(False).height == 0
    for node in (AGG, PY, SQL):
        assert step(node, before, {}, LIMITS, schema_only=True).visible(True).height == 0
    for groups in ([], ["score"], ["department_name", "score"]):
        for grouped_node in (AGG, PY):
            with pytest.raises(ValueError, match="分析"):
                step(grouped_node.model_copy(update={"groups": groups}), before, {}, LIMITS)
    for stage in (before, step(AGG, before, {}, LIMITS)):
        with pytest.raises(ValueError, match="不允许筛选"):
            step(
                FilterNode(id="filter", type="filter", column="department_name", parameter="dept"),
                stage,
                {"dept": "甲"},
                LIMITS,
            )


@pytest.mark.parametrize("n", [4, 5])
def test_protected_branch(n: int) -> None:
    state = source(n)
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
            source(5),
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
    with pytest.raises(ValueError, match="不允许筛选"):
        step(FilterNode(id="name", type="filter", column="department_name", value="张三"), source(5), {}, LIMITS)
    for module in ("os", "socket", "pathlib", "ctypes", "builtins", "importlib", "io", "subprocess"):
        with pytest.raises(ValueError, match="Python"):
            compute(f"import {module}\ndef compute(df): return 1", pl.DataFrame(), [], set(), True, LIMITS)
