"""多输入图的零行推导与实际执行。对象撤权由真实库 API 用例覆盖。"""

import asyncio
from dataclasses import replace
from uuid import UUID, uuid4

import polars as pl
import pytest
from pydantic import ValidationError

from app.core.errors import AppError
from app.engine.analytics.combine import CombinationError, check_cardinality, combine
from app.engine.analytics.execution import Execution, PortCache
from app.engine.analytics.graph import PlanGraph
from app.engine.analytics.isolation import Pipe
from app.engine.analytics.nodes import JoinNode, LookupNode, UnionNode
from app.engine.analytics.plan import Plan, State
from app.engine.analytics.sandbox import ROW_DEPARTMENT, View
from app.modules.analysis.schemas import Run
from app.modules.analysis.validation import evaluate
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
    kind: str,
    *,
    protect: bool = True,
    groups: tuple[str, ...] = ("department_name",),
    measure: str = "score",
    **options: object,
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
                        {"op": "sum", "column": measure, "alias": "total"},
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
        dataset_versions={key: i for i, key in enumerate(views, 1)},
        views=views,
        values={},
        threshold=5,
        mode="run",
    )


def execute(g: PlanGraph, left: View = TABLE, right: View = TABLE):
    views = {A: left, B: right}
    return asyncio.run(
        evaluate(g, [], Run(version=1, node_id=g.target), views, LIMITS, False, [], execution=execution_for(views))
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
        result = execute(graph(kind, groups=("department_name", "right_score")), person(), right)[-1]
        assert sorted((r["department_name"], r["people"], r["right_score"]) for r in result.rows) == [
            ("乙", 5, None),
            ("甲", 5, 11),
        ]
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
        (replace(person() if kind == "lookup" else TABLE, authorized_departments=None), TABLE),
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
    selected.validate({A: person()}, [], None, LIMITS, other_sources={B: True})
    assert selected.issues[0].code == "person_sources"
    selected.validate({A: person()}, [], None, LIMITS)
    assert selected.issues[0].code == "unknown_state"


@pytest.mark.parametrize("kind", ["join", "union", "lookup"])
def test_fact_sources_follow_ports_and_ordinals(kind: str) -> None:
    views = {A: person() if kind == "lookup" else TABLE, B: TABLE}
    result = asyncio.run(
        evaluate(graph(kind), [], Run(version=1), views, LIMITS, False, [], execution=execution_for(views))
    )
    assert result.facts.sources("combine") == (("a", "output"), ("b", "output"))
    if kind == "lookup":
        assert result.facts.sources("agg") == (("combine", "output"),)
        assert {fact.node_id for fact in result.facts.issued} == {"agg"}
    else:
        assert not result.facts.issued


@pytest.mark.parametrize("key", ["score", "person", "department_key", "other_attribute"])
@pytest.mark.parametrize("complete", [True, False])
def test_lookup_rejects_conditional_count_before_matching(key: str, complete: bool) -> None:
    # 甲部门仅一人的两条记录为 9999。无论维表是否覆盖该值，都必须在匹配前拒绝。
    left = person()
    left = replace(
        left,
        frame=left.frame.with_columns(
            pl.when(pl.col("person") == 0).then(9999).otherwise(pl.col("score")).alias("score")
        ),
    )
    frame = pl.DataFrame(
        {"key": [9999, 10, 10], "score": [1, 0, 0], ROW_DEPARTMENT: ["private_a", "private_a", "private_b"]}
    )
    right = replace(TABLE, frame=frame if complete else frame.tail(2))
    g = graph("lookup", left_key=key, right_key="key", measure="right_score")
    g.validate({A: left, B: right}, [], None, LIMITS)
    issue = g.issues[0]
    assert (issue.code, issue.field, issue.node_id) == ("lookup_key", "left_key", "combine")
    with pytest.raises(AppError) as err:
        execute(g, left, right)
    assert "lookup_key" in str(err.value.detail)
    node = next(n for n in g.plan.nodes if isinstance(n, LookupNode))
    with pytest.raises(CombinationError, match="lookup_key"):
        combine(node, [State(left), State(right)], LIMITS)


@pytest.mark.parametrize(
    ("kind", "config"),
    [
        ("filter", {"column": "right_score", "value": 1}),
        ("split", {"column": "right_score", "value": 1}),
        (
            "sql",
            {
                "sql": "select department_name,sum(case when right_score in (1) then score else 0 end) "
                "from dataset group by department_name"
            },
        ),
        ("sql", {"sql": "select department_name,count(right_score) from dataset group by department_name"}),
        (
            "sql",
            {
                "sql": "select department_name,sum(score) filter(where right_score in (1)) "
                "from dataset group by department_name"
            },
        ),
        (
            "python",
            {
                "groups": ["department_name"],
                "code": 'def compute(group_df): return {"total": group_df["right_score"].sum()}',
                "code_source": "user",
            },
        ),
    ],
)
def test_lookup_labels_cannot_filter_or_compute(kind: str, config: dict[str, object]) -> None:
    plan = graph("lookup").plan.model_dump()
    plan["nodes"][-1].update(type=kind, config=config)
    g = PlanGraph(Plan.model_validate(plan))
    g.validate({A: person(), B: TABLE}, [], None, LIMITS)
    assert g.issues[0].code == ("lookup_needs_protection" if kind in {"filter", "split"} else "invalid_config")


@pytest.mark.parametrize(
    ("kind", "config"),
    [
        ("aggregate", {"groups": ["key"], "measures": [{"op": "sum", "column": "score", "alias": "total"}]}),
        ("sql", {"sql": "select key, sum(score) from dataset group by key"}),
        ("python", {"code": 'def compute(df): return df["score"]*2', "code_source": "user"}),
    ],
)
@pytest.mark.parametrize("operation", ["join", "union"])
def test_derived_output_cannot_be_combined(kind: str, config: dict[str, object], operation: str) -> None:
    plan = graph(operation).plan.model_dump()
    plan["nodes"].append({"type": kind, "id": "derived", "config": config, "config_version": 1})
    edge = next(e for e in plan["edges"] if e["source"] == "a")
    edge["source"] = "derived"
    plan["edges"].append({**edge, "id": "before", "source": "a", "target": "derived", "target_port": "main"})
    g = PlanGraph(Plan.model_validate(plan))
    g.validate({A: TABLE, B: TABLE}, [], None, LIMITS)
    assert g.states["derived", "output"].department_key is None
    assert [(i.node_id, i.code) for i in g.issues] == [("combine", "missing_department")]


@pytest.mark.parametrize(("kind", "code"), [("join", "join_type"), ("union", "union_schema")])
def test_runtime_type_drift_has_fixed_code(monkeypatch: pytest.MonkeyPatch, kind: str, code: str) -> None:
    write = Pipe.write_frame
    right = replace(TABLE, frame=TABLE.frame.clone())

    def drift(pipe: Pipe, frame: pl.DataFrame, rows: int) -> None:
        if frame is right.frame:
            frame = frame.cast({"score": pl.Float64})
        write(pipe, frame, rows)

    monkeypatch.setattr(Pipe, "write_frame", drift)
    g = graph("join", left_key="score", right_key="score") if kind == "join" else graph(kind)
    with pytest.raises(AppError) as err:
        execute(PlanGraph(g.plan, "combine"), right=right)
    assert code in str(err.value.detail)
    assert "combine" in str(err.value.detail)


@pytest.mark.parametrize(
    ("kind", "config"),
    [
        (
            "sql",
            {"sql": "select department_name,right_score,avg(score) from dataset group by department_name,right_score"},
        ),
        (
            "python",
            {
                "groups": ["department_name", "right_score"],
                "code": 'def compute(df): return {"avg": df["score"].mean()}',
                "code_source": "user",
            },
        ),
    ],
)
@pytest.mark.parametrize("size", [4, 5])
def test_lookup_labels_preserve_partition_in_code(kind: str, config: dict[str, object], size: int) -> None:
    plan = graph("lookup").plan.model_dump()
    plan["nodes"][-1].update(type=kind, config=config)
    # 同一个标签覆盖两个部门也不能把它们合成一个组。
    right = replace(TABLE, frame=TABLE.frame.with_columns(pl.lit(1).alias("score")))
    result = execute(PlanGraph(Plan.model_validate(plan), "agg"), person(size), right)[-1]
    assert result.suppressed == (size < 5)
    if size < 5:
        assert result.small_groups == 1
        assert all(v is None for row in result.rows for v in row.values())
    else:
        assert sorted((row["department_name"], row["right_score"]) for row in result.rows) == [("乙", 1), ("甲", 1)]


def filtered_lookup() -> Plan:
    plan = graph("lookup", groups=("department_name", "right_score")).plan.model_dump()
    plan["nodes"].append(
        {
            "id": "filter_right",
            "type": "filter",
            "config_version": 1,
            "config": {"column": "score", "op": "ne", "value": 1},
        }
    )
    edge = next(e for e in plan["edges"] if e["source"] == "b")
    edge["source"] = "filter_right"
    plan["edges"].append({**edge, "id": "before", "source": "b", "target": "filter_right", "target_port": "main"})
    return Plan.model_validate(plan)


def three_departments(small: str, size: int = 2) -> tuple[View, View]:
    scope = SCOPE | {"private_c"}
    left = person(size)
    if small == "丙":
        left = replace(
            left,
            frame=left.frame.with_columns(
                pl.col("department_key").replace({"private_a": "private_c"}),
                pl.col("department_name", "_department_match").replace({"甲": "丙"}),
            ),
        )
    right = pl.DataFrame(
        {"key": ["甲", "乙", "丙"], "score": [1, 2, 3], ROW_DEPARTMENT: ["private_a", "private_b", "private_c"]}
    )
    return replace(left, authorized_departments=scope), replace(TABLE, frame=right, authorized_departments=scope)


@pytest.mark.parametrize("target", [None, "agg"])
def test_filtered_lookup_cannot_locate_a_suppressed_department(target: str | None) -> None:
    baseline = graph("lookup", groups=("department_name", "right_score")).plan
    for small in ("甲", "丙"):
        left, right = three_departments(small)
        for plan in (baseline, filtered_lookup()):
            result = execute(PlanGraph(plan, target), left, right)[-1]
            assert result.suppressed
            assert result.small_groups == 1
            assert result.rows == [{"department_name": None, "right_score": None, "total": None, "people": None}]


@pytest.mark.parametrize("filtered", [True, False])
def test_parent_verifies_labels_after_select_and_rename(monkeypatch: pytest.MonkeyPatch, filtered: bool) -> None:
    left, right = three_departments("甲", size=5)
    plan = (
        filtered_lookup() if filtered else graph("lookup", groups=("department_name", "right_score")).plan
    ).model_dump()
    plan["nodes"].append(
        {
            "id": "show",
            "type": "select_rename",
            "config_version": 1,
            "config": {"columns": {"department_name": "dept", "right_score": "label"}},
        }
    )
    plan["edges"].append(
        {"id": "end", "source": "agg", "source_port": "output", "target": "show", "target_port": "main", "ordinal": 0}
    )
    target = PlanGraph(Plan.model_validate(plan), "show")
    result = execute(target, left, right)[-1]
    assert sorted((r["dept"], r["label"]) for r in result.rows) == [("乙", 2), ("甲", None if filtered else 1)]
    read = Pipe.read_frame

    def tamper(pipe: Pipe, rows: int) -> pl.DataFrame:
        frame = read(pipe, rows)
        if "label" not in frame.columns:
            return frame
        return frame.with_columns(pl.col("label").fill_null(99) if filtered else pl.col("label").reverse())

    monkeypatch.setattr(Pipe, "read_frame", tamper)
    with pytest.raises(AppError) as err:
        execute(target, left, right)
    assert str(err.value.__cause__) == "输出与授权部门分区不一致"


def test_lookup_duplicates_in_unpopulated_department_always_fail() -> None:
    for group in ("甲", "丙"):
        left, right = three_departments(group)
        left = replace(left, authorized_departments=frozenset(left.frame["department_key"]))
        right = replace(right, frame=pl.concat([right.frame, right.frame.head(1)]))
        with pytest.raises(AppError) as err:
            execute(graph("lookup"), left, right)
        assert "duplicate_right_key" in str(err.value.detail)


@pytest.mark.parametrize("kind", ["join", "union"])
def test_person_input_fails_before_join_or_union_row_checks(kind: str) -> None:
    node = next(n for n in graph(kind).plan.nodes if isinstance(n, JoinNode | UnionNode))
    duplicate = replace(TABLE, frame=pl.concat([TABLE.frame, TABLE.frame]))
    for size in (0, 2, 5):
        with pytest.raises(CombinationError, match="person_combination"):
            combine(node, [State(person(size)), State(duplicate)], replace(LIMITS, source_max_rows=1))


def test_lookup_matches_department_name_before_display_suffix() -> None:
    left = person()
    labeled = replace(
        left, frame=left.frame.with_columns((pl.col("department_name") + " · 短码").alias("department_name"))
    )
    *_, lookup, result = execute(graph("lookup", groups=("department_name", "right_score")), labeled)
    assert "_department_match" not in lookup.model_dump_json()
    assert sorted((row["department_name"], row["right_score"]) for row in result.rows) == [
        ("乙 · 短码", 22),
        ("甲 · 短码", 11),
    ]


@pytest.mark.parametrize(("size", "message"), [(4, "隐藏结果携带了数据"), (5, "输出与授权部门分区不一致")])
def test_parent_checks_lookup_against_original_person_partition(
    monkeypatch: pytest.MonkeyPatch, size: int, message: str
) -> None:
    # 只改汇总端口。保持 IPC 列类型不变，模拟子进程回传含数值的占位行或错误的部门分区。
    read = Pipe.read_frame

    def altered(pipe: Pipe, rows: int) -> pl.DataFrame:
        frame = read(pipe, rows)
        if "people" not in frame.columns:
            return frame
        if size == 4:
            return frame.with_columns(pl.col("people").fill_null(1))
        return frame.head(1)

    monkeypatch.setattr(Pipe, "read_frame", altered)
    with pytest.raises(AppError) as error:
        execute(PlanGraph(graph("lookup").plan, "agg"), person(size))
    assert str(error.value.__cause__) == message


def test_lookup_preserves_partition_and_suppression() -> None:
    for n in [4, 5]:
        plan = graph("lookup", groups=("department_name", "right_score")).plan
        preview = execute(PlanGraph(plan, "combine"), person(n))[-1]
        assert preview.schema_only
        assert not preview.rows
        *_, lookup, result = execute(PlanGraph(plan), person(n))
        assert preview.columns == lookup.columns
        summary = execute(PlanGraph(plan, "agg"), person(n))[-1]
        assert (summary.rows, summary.small_groups) == (result.rows, result.small_groups)
        assert lookup.schema_only
        assert not lookup.rows
        assert lookup.dimensions == ["department_name", "right_score"]
        assert set(lookup.columns) == {"department_name", "score", "right_score"}
        if n == 4:
            assert result.suppressed
            assert result.small_groups == 1
            assert not any(any(row.values()) for row in result.rows)
        else:
            assert sorted((r["people"], r["total"], r["right_score"]) for r in result.rows) == [
                (5, 100, 11),
                (5, 100, 22),
            ]
    assert graph("lookup", protect=False).issues[0].code == "lookup_needs_protection"
    for groups in [(), ("right_score",), ("department_name", "score")]:
        with pytest.raises(AppError) as err:
            execute(graph("lookup", groups=groups), person())
        assert "partition_not_department" in str(err.value.detail)
    with pytest.raises(AppError) as err:
        execute(graph("lookup", measure="right_score"), person())
    assert "invalid_config" in str(err.value.detail)
    # 查维不物化人员连接，即使右侧为空，也必须复用未经删改的同一份人员明细。
    v = person()
    lookup = next(n for n in graph("lookup").plan.nodes if isinstance(n, LookupNode))
    state = combine(lookup, [State(v), State(replace(TABLE, frame=TABLE.frame.clear()))], LIMITS)
    assert state.view.frame is v.frame
    for frame in (TABLE.frame.head(1), pl.concat([TABLE.frame, TABLE.frame])):
        with pytest.raises(CombinationError, match="join_cardinality"):
            check_cardinality(TABLE, frame, True)
