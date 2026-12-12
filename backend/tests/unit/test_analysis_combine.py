"""多输入图的零行推导与实际执行。对象撤权由真实库 API 用例覆盖。"""

import asyncio
from dataclasses import replace
from uuid import UUID, uuid4

import polars as pl
import pytest
from pydantic import ValidationError

from app.core.errors import AppError
from app.engine.analytics.combine import CombinationError, check_cardinality
from app.engine.analytics.execution import Execution, PortCache
from app.engine.analytics.graph import PlanGraph
from app.engine.analytics.isolation import Pipe
from app.engine.analytics.plan import Plan
from app.engine.analytics.sandbox import ROW_DEPARTMENT, View
from app.modules.analysis.schemas import Run
from app.modules.analysis.service import _evaluate
from tests.unit.test_analysis_plan import DOMAIN, LIMITS, source

A, B = uuid4(), uuid4()
SCOPE = frozenset({"private_a", "private_b"})
TABLE = View(
    "dataset",
    pl.DataFrame({"key": ["甲", "乙"], "score": [11, 22], ROW_DEPARTMENT: ["private_a", "private_b"]}),
    frozenset({"score"}),
    ("key",),
    None,
    DOMAIN,
    ROW_DEPARTMENT,
    SCOPE,
)


def person(n: int = 5) -> View:
    return replace(source(n).view, authorized_departments=SCOPE)


def graph(
    kind: str, *, protect: bool = True, groups: tuple[str, ...] = ("department_name",), **options: object
) -> PlanGraph:
    config = (
        {} if kind == "union" else {"left_key": "department_name" if kind == "lookup" else "key", "right_key": "key"}
    )
    nodes: list[dict[str, object]] = [
        {"type": "dataset", "id": k, "config_version": 1, "config": {"dataset_id": v}} for k, v in [("a", A), ("b", B)]
    ]
    nodes.append({"type": kind, "id": "combine", "config_version": 1, "config": {**config, **options}})
    edges = [
        {
            "id": k,
            "source": k,
            "source_port": "output",
            "target": "combine",
            "target_port": "main" if kind == "union" else p,
            "ordinal": i if kind == "union" else 0,
        }
        for i, (k, p) in enumerate([("a", "left"), ("b", "right")])
    ]
    if kind == "lookup" and protect:
        nodes.append(
            {
                "type": "aggregate",
                "id": "agg",
                "config_version": 1,
                "config": {
                    "groups": list(groups),
                    "measures": [
                        {"op": "sum", "column": "right_score", "alias": "total"},
                        {"op": "distinct_person", "alias": "people"},
                    ],
                },
            }
        )
        edges.append(
            {
                "id": "c",
                "source": "combine",
                "source_port": "output",
                "target": "agg",
                "target_port": "main",
                "ordinal": 0,
            }
        )
    return PlanGraph(Plan.model_validate({"schema_version": 2, "nodes": nodes, "edges": edges[::-1]}))


def execution_for(views: dict[UUID, View]) -> Execution:
    return Execution(
        tenant=uuid4(),
        account=uuid4(),
        employee=uuid4(),
        policy=1,
        config=(1, 1),
        dataset_versions={A: 1, B: 2},
        views=views,
        values={},
        threshold=5,
        mode="run",
    )


def execute(g: PlanGraph, left: View = TABLE, right: View = TABLE):
    views = {A: left, B: right}
    return asyncio.run(
        _evaluate(g, [], Run(version=1, node_id=g.target), views, LIMITS, False, [], execution=execution_for(views))
    ).nodes


@pytest.mark.parametrize("kind", ["union", "join"])
def test_reuse_depends_on_both_inputs_and_port_order(kind: str) -> None:
    views = {A: TABLE, B: TABLE}
    execution = PortCache(execution_for(views).scope)
    original = graph(kind)
    for node in original.order:
        execution.key(original, node, "output")
    first = execution.keys["combine", "output"]
    reversed_edges = graph(kind)
    for edge in reversed_edges.plan.edges:
        edge.source = "b" if edge.source == "a" else "a"
    swapped = PlanGraph(reversed_edges.plan)
    assert execution.key(swapped, swapped.order[-1], "output") != first
    for root in ("a", "b"):
        original_key = execution.keys[root, "output"]
        execution.keys[root, "output"] = "changed"
        assert execution.key(original, original.order[-1], "output") != first
        execution.keys[root, "output"] = original_key


@pytest.mark.parametrize("how", ["left", "inner"])
def test_join_forces_department_equality_and_unique_key(how: str) -> None:
    right = replace(TABLE, frame=TABLE.frame.with_columns(pl.lit("甲").alias("key")))
    result = execute(graph("join", how=how), right=right)[-1]
    assert result.rows == [{"key": "甲", "score": 11, "right_score": 11}] + (
        [{"key": "乙", "score": 22, "right_score": None}] if how == "left" else []
    )
    assert ROW_DEPARTMENT not in result.model_dump_json()
    assert result.dimensions == ["key"]


@pytest.mark.parametrize("kind", ["join", "union", "lookup"])
def test_scope_intersection_never_filters_person(kind: str) -> None:
    right = replace(TABLE, frame=TABLE.frame.head(1), authorized_departments=frozenset({"private_a"}))
    if kind == "lookup":
        with pytest.raises(AppError) as err:
            execute(graph(kind), person(), right)
        assert "lookup_population" in str(err.value.detail)
    else:
        result = execute(graph(kind), right=right)[-1]
        assert [row["key"] for row in result.rows] == ["甲"] * (2 if kind == "union" else 1)


@pytest.mark.parametrize("kind", ["join", "lookup"])
def test_duplicate_right_key(kind: str) -> None:
    duplicate = replace(TABLE, frame=pl.concat([TABLE.frame, TABLE.frame]))
    with pytest.raises(AppError) as err:
        execute(graph(kind), person() if kind == "lookup" else duplicate, duplicate)
    assert "duplicate_right_key" in str(err.value.detail)


def test_union_strict_and_ordered() -> None:
    other = replace(TABLE, frame=TABLE.frame.reverse())
    result = execute(graph("union"), right=other)[-1]
    assert [row["score"] for row in result.rows] == [11, 22, 22, 11]
    for bad in [
        replace(TABLE, frame=TABLE.frame.select("score", "key", ROW_DEPARTMENT)),
        replace(TABLE, frame=TABLE.frame.cast({"score": pl.Float64})),
        replace(TABLE, dimensions=("key", "score"), measures=frozenset()),
        replace(TABLE, frame=TABLE.frame.rename({"score": "other"}), measures=frozenset({"other"})),
    ]:
        with pytest.raises(AppError) as err:
            execute(graph("union"), right=bad)
        assert "union_schema" in str(err.value.detail)
    with pytest.raises(ValidationError):
        graph("union", how="intersect")
    for how in ["cross", "outer", "right", "anti"]:
        with pytest.raises(ValidationError):
            graph("join", how=how)
    with pytest.raises(AppError):
        execute(
            graph("join", left_key="score", right_key="score"),
            right=replace(TABLE, frame=TABLE.frame.cast({"score": pl.Float64})),
        )


@pytest.mark.parametrize("kind", ["join", "lookup", "union"])
def test_sources_and_ownership(kind: str) -> None:
    for left, right in [
        (person(), person()),
        (TABLE, person()),
        (TABLE, replace(TABLE, department_domain=uuid4())),
        (TABLE, replace(TABLE, department_identity=None)),
    ]:
        with pytest.raises(AppError):
            execute(graph(kind), left, right)
    if kind != "lookup":
        with pytest.raises(AppError):
            execute(graph(kind), person())
    else:
        with pytest.raises(AppError):
            execute(graph(kind))
    selected = PlanGraph(graph(kind).plan, "a")
    selected.validate({A: person(), B: person()}, [], None, LIMITS)
    assert selected.issues[0].code == "person_sources"


@pytest.mark.parametrize("kind", ["join", "union", "lookup"])
def test_fact_sources_follow_ports_and_ordinals(kind: str) -> None:
    views = {A: person() if kind == "lookup" else TABLE, B: TABLE}
    result = asyncio.run(
        _evaluate(graph(kind), [], Run(version=1), views, LIMITS, False, [], execution=execution_for(views))
    )
    assert result.facts.sources("combine") == (("a", "output"), ("b", "output"))
    if kind == "lookup":
        assert result.facts.sources("agg") == (("combine", "output"),)
        assert {fact.node_id for fact in result.facts.issued} == {"agg"}
    else:
        assert not result.facts.issued


def test_lookup_matches_department_name_before_display_suffix() -> None:
    left = person()
    labeled = replace(
        left, frame=left.frame.with_columns((pl.col("department_name") + " · 短码").alias("department_name"))
    )
    *_, lookup, result = execute(graph("lookup"), labeled)
    assert "_department_match" not in lookup.model_dump_json()
    assert sorted((row["department_name"], row["total"]) for row in result.rows) == [
        ("乙 · 短码", 220),
        ("甲 · 短码", 110),
    ]


@pytest.mark.parametrize(("size", "message"), [(4, "隐藏结果携带了数据"), (5, "输出与授权部门分区不一致")])
def test_parent_checks_lookup_against_original_person_partition(
    monkeypatch: pytest.MonkeyPatch, size: int, message: str
) -> None:
    # 只预览汇总端口。保持 IPC 列类型不变，模拟子进程回传含数值的占位行或错误的部门分区。
    read = Pipe.read_frame

    def altered(pipe: Pipe, rows: int) -> pl.DataFrame:
        frame = read(pipe, rows)
        if size == 4:
            return frame.with_columns(pl.col("people").fill_null(1))
        return frame.head(1)

    monkeypatch.setattr(Pipe, "read_frame", altered)
    with pytest.raises(AppError) as error:
        execute(PlanGraph(graph("lookup").plan, "agg"), person(size))
    assert str(error.value.__cause__) == message


def test_lookup_preserves_partition_and_suppression() -> None:
    for n in [4, 5]:
        plan = graph("lookup").plan
        (preview,) = execute(PlanGraph(plan, "combine"), person(n))
        assert preview.schema_only
        assert not preview.rows
        *_, lookup, result = execute(PlanGraph(plan), person(n))
        assert preview.columns == lookup.columns
        (summary,) = execute(PlanGraph(plan, "agg"), person(n))
        assert (summary.rows, summary.small_groups) == (result.rows, result.small_groups)
        assert lookup.schema_only
        assert not lookup.rows
        assert lookup.dimensions == ["department_name"]
        assert set(lookup.columns) == {"department_name", "score", "right_score"}
        if n == 4:
            assert result.suppressed
            assert result.small_groups == 1
            assert not any(any(row.values()) for row in result.rows)
        else:
            assert sorted((r["people"], r["total"]) for r in result.rows) == [(5, 110), (5, 220)]
    assert graph("lookup", protect=False).issues[0].code == "lookup_needs_protection"
    for groups in [(), ("right_score",), ("department_name", "right_score")]:
        with pytest.raises(AppError) as err:
            execute(graph("lookup", groups=groups), person())
        assert "partition_not_department" in str(err.value.detail)
    with pytest.raises(AppError):
        execute(graph("lookup", left_key="person"), person())
    # 左查未匹配不能以部分有值的度量做差分。
    with pytest.raises(AppError):
        execute(graph("lookup"), person(), replace(TABLE, frame=TABLE.frame.head(1)))
    v = person()
    for frame in [
        v.frame.head(1),
        pl.concat([v.frame, v.frame]),
        v.frame.reverse(),
        v.frame.with_columns(pl.lit("other").alias("department_key")),
    ]:
        with pytest.raises(CombinationError):
            check_cardinality(v, frame, True)
