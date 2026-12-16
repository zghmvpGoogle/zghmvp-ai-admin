"""画布编译、保护传播和受限 Python 边界。"""

from dataclasses import replace
from unittest.mock import patch
from uuid import uuid4

import polars as pl
import pytest

from app.ai.egress import EGRESS_WHITELIST
from app.db.ai_enums import AiScene
from app.engine.analytics.graph import PlanGraph
from app.engine.analytics.isolation import LimitExceeded
from app.engine.analytics.nodes import (
    AggregateConfig,
    AggregateNode,
    ConditionConfig,
    DatasetConfig,
    DatasetNode,
    FilterNode,
    Measure,
    OutputConfig,
    OutputNode,
    PythonConfig,
    PythonNode,
    RatioConfig,
    RatioNode,
    SelectConfig,
    SelectNode,
    SortConfig,
    SortNode,
    SqlConfig,
    SqlNode,
)
from app.engine.analytics.plan import Edge, Plan, State, step
from app.engine.analytics.python_sandbox import compute
from app.engine.analytics.sandbox import DEPARTMENT_MATCH, Limits, View

DOMAIN = uuid4()
LIMITS = Limits(5, 256, 1, 5, 100)
GROUPS = ["department_name"]
AGG = AggregateNode(
    type="aggregate",
    id="agg",
    config_version=1,
    config=AggregateConfig(
        groups=GROUPS,
        measures=[Measure(op="sum", column="score", alias="total"), Measure(op="distinct_person", alias="people")],
        display="pivot",
    ),
)
PY = PythonNode(
    type="python",
    id="python",
    config_version=1,
    config=PythonConfig(
        groups=GROUPS, code='def compute(group_df): return {"average": group_df["score"].mean()}', code_source="user"
    ),
)
SQL = SqlNode(
    type="sql",
    id="sql",
    config_version=1,
    config=SqlConfig(sql="select department_name, avg(score) from dataset group by department_name"),
)


def source(n: int) -> State:
    size = n + 5
    frame = pl.DataFrame(
        {
            "person": list(range(size)) * 2,
            "department_name": (["甲"] * n + ["乙"] * 5) * 2,
            DEPARTMENT_MATCH: (["甲"] * n + ["乙"] * 5) * 2,
            "department_key": (["private_a"] * n + ["private_b"] * 5) * 2,
            "score": [10] * size * 2,
        }
    )
    return State(View("dataset", frame, frozenset({"score"}), tuple(GROUPS), "person", DOMAIN, "department_key"))


@pytest.mark.parametrize("node", [AGG, SQL, PY], ids=["aggregate", "sql", "python"])
@pytest.mark.parametrize(("a", "b", "threshold", "small"), [(3, 2, 5, 2), (5, 5, 5, 0), (5, 5, 6, 2), (0, 0, 5, 0)])
def test_department_partitions(
    node: AggregateNode | SqlNode | PythonNode, a: int, b: int, threshold: int, small: int
) -> None:
    # 这里验证三种算子按编号分区、去重和隐藏。原名重名与范围裁剪由 API 的 test_same_name_departments 覆盖，
    # 消歧后仍重名由 test_ambiguous_department_label_rejected 验证 View 拒绝。
    labels = ["销售部（华东区）", "销售部（华南区）"]
    frame = pl.DataFrame(
        {
            "person": list(range(a + b)) * 2,
            "department_key": (["private_a"] * a + ["private_b"] * b) * 2,
            "department_name": ([labels[0]] * a + [labels[1]] * b) * 2,
            "score": ([1] * a + [2] * b) * 2,
        },
        schema={"person": pl.Int64, "department_key": pl.String, "department_name": pl.String, "score": pl.Int64},
    )
    state = State(replace(source(5).view, frame=frame))
    result = step(node, state, {}, replace(LIMITS, threshold=threshold))
    assert result.small_groups == small
    assert result.hidden == bool(small)
    visible = result.visible(False).sort("department_name")
    if small:
        assert visible.rows() == [(None,) * visible.width]
    elif not a:
        assert visible.is_empty()
        assert visible.schema["department_name"] == pl.String
    elif node == AGG:
        assert visible.rows() == [(labels[0], 10, 5), (labels[1], 20, 5)]
    else:
        assert visible.rows() == [(labels[0], 1), (labels[1], 2)]
    for stage in (state, result):
        for schema in (True, False):
            assert "department_key" not in stage.visible(schema).columns
            assert "private_" not in str(stage.visible(schema).to_dicts())


@pytest.mark.parametrize("node", [AGG, SQL, PY], ids=["aggregate", "sql", "python"])
def test_ambiguous_department_label_rejected(node: AggregateNode | SqlNode | PythonNode) -> None:
    state = source(3)
    frame = state.view.frame.with_columns(pl.lit("销售部").alias("department_name"))
    with pytest.raises(ValueError, match="部门"):
        step(node, State(replace(state.view, frame=frame)), {}, LIMITS)


def test_python_partition_is_opaque_and_skips_empty_inputs() -> None:
    state = source(5)
    empty = State(replace(state.view, frame=state.view.frame.clear()))
    with patch("app.engine.analytics.plan.compute", wraps=compute) as worker:
        step(PY, empty, {}, LIMITS)
        step(PY, source(4), {}, LIMITS)
        with pytest.raises(ValueError, match="Python"):
            step(
                PY.model_copy(
                    update={
                        "config": PY.config.model_copy(
                            update={"code": 'def compute(df): return df["department_key"].sum()'}
                        )
                    }
                ),
                empty,
                {},
                LIMITS,
            )
        worker.assert_not_called()
        step(PY, state, {}, LIMITS)
        worker.assert_called_once()
        _, inputs, groups, measures, *_ = worker.call_args.args
        assert inputs.columns == [*groups, "score"]
        assert measures == {"score"}
        assert sorted(inputs[groups[0]].unique()) == [0, 1]


def test_python_accepts_measure_named_like_join_suffix() -> None:
    v = source(5).view
    name = "department_name_right"
    state = State(replace(v, frame=v.frame.rename({"score": name}), measures=frozenset({name})))
    node = PY.model_copy(
        update={"config": PY.config.model_copy(update={"code": PY.config.code.replace("score", name)})}
    )
    assert step(node, state, {}, LIMITS).visible(False)["average"].to_list() == [10, 10]


def test_count_small_partitions_without_disclosing_values() -> None:
    # 两个小组超过一行上限，仍须在截断前统一抑制。
    limits = Limits(6, 256, 1, 5, 1)
    state = source(4)
    for node in (AGG, PY, SQL):
        protected = step(node, state, {}, limits)
        assert protected.small_groups == 2
        assert protected.visible(False).drop_nulls().is_empty()
        assert (
            step(
                OutputNode(type="output", id="out", config_version=1, config=OutputConfig()), protected, {}, limits
            ).small_groups
            == 2
        )


def test_branch_and_schema() -> None:
    root = DatasetNode(type="dataset", id="root", config_version=1, config=DatasetConfig(dataset_id=uuid4()))
    nodes = [root, AGG, PY, SQL]
    edges = [
        Edge(id="edge_" + k, source="root", target=k, source_port="output", target_port="main", ordinal=0)
        for k in ("agg", "sql", "python")
    ]
    plan = Plan(schema_version=2, nodes=nodes, edges=edges)
    assert PlanGraph(plan, "python").order == [root, PY]
    assert PlanGraph(plan).order == nodes
    for bad in [
        edges[:-1],
        [*edges, edges[0].model_copy(update={"id": "extra", "source": "sql"})],
        [edges[0].model_copy(update={"source": "agg"}), *edges[1:]],
    ]:
        assert PlanGraph(plan.model_copy(update={"edges": bad})).issues
    assert PlanGraph(plan.model_copy(update={"nodes": [root, root.model_copy(update={"id": "other"})]})).issues
    before = source(5)
    assert before.visible(False).columns == [*GROUPS, "score"]
    assert before.visible(False).height == 0
    for node in (AGG, PY, SQL):
        assert step(node, before, {}, LIMITS, schema_only=True).visible(True).height == 0
    for groups in ([], ["score"], ["department_name", "score"]):
        for grouped_node in (AGG, PY):
            with pytest.raises(ValueError, match="分析"):
                step(
                    grouped_node.model_copy(
                        update={"config": grouped_node.config.model_copy(update={"groups": groups})}
                    ),
                    before,
                    {},
                    LIMITS,
                )
    for stage in (before, step(AGG, before, {}, LIMITS)):
        with pytest.raises(ValueError, match="不允许筛选"):
            step(
                FilterNode(
                    id="filter",
                    type="filter",
                    config_version=1,
                    config=ConditionConfig(column="department_name", parameter="dept"),
                ),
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
        RatioNode(
            type="post_calc",
            id="ratio",
            config_version=1,
            config=RatioConfig(numerator="total", denominator="people", alias="average"),
        ),
        SelectNode(
            type="select_rename", id="cols", config_version=1, config=SelectConfig(columns={"average": "per_person"})
        ),
        SortNode(type="sort", id="sort", config_version=1, config=SortConfig(column="per_person")),
        OutputNode(type="output", id="out", config_version=1, config=OutputConfig()),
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
        'df["department_key"].sum()',
    ],
)
def test_reject_python_capabilities(expr: str) -> None:
    with pytest.raises(ValueError, match="Python"):
        step(
            PY.model_copy(update={"config": PY.config.model_copy(update={"code": f"def compute(df): return {expr}"})}),
            source(5),
            {},
            LIMITS,
        )


def test_resource_limits() -> None:
    for limits, frame, error in [
        (replace(LIMITS, timeout_seconds=1e-8), pl.DataFrame({"score": [1, 2]}), TimeoutError),
        (
            replace(LIMITS, memory_mb=1, source_max_rows=100000),
            pl.DataFrame({"score": list(range(60_000))}),
            LimitExceeded,
        ),
        (replace(LIMITS, source_max_rows=1), pl.DataFrame({"score": [1, 2]}), LimitExceeded),
    ]:
        with pytest.raises(error):
            compute('def compute(df): return df["score"]*2', frame, [], {"score"}, False, limits)


def test_sql_row_limit_raises_limit_exceeded() -> None:
    from app.engine.analytics.sandbox import aggregate_with_protection

    frame = pl.DataFrame({"region": ["东区", "西区", "南区"], "amount": [10.0, 20.0, 30.0]})
    view = View("dataset", frame, frozenset({"amount"}), ("region",), None)
    with pytest.raises(LimitExceeded, match="行数上限"):
        aggregate_with_protection(
            "select region, sum(amount) from dataset group by region",
            view,
            replace(LIMITS, max_rows=2),
        )


def test_assistant_keys() -> None:
    assert not EGRESS_WHITELIST[AiScene.ASSISTANT_CHAT].intersection(
        {"employee_label", "rank", "department_rank", "total_score", "department_key", "person_key"}
    )


def test_numeric_dimension_preserved() -> None:
    state = State(
        View("dataset", pl.DataFrame({"dept": [1, 2], "amount": [10, 20]}), frozenset({"amount"}), ("dept",), None)
    )
    renamed = step(
        SelectNode(
            type="select_rename",
            id="selected",
            config_version=1,
            config=SelectConfig(columns={"dept": "region", "amount": "sales"}),
        ),
        state,
        {},
        LIMITS,
    )
    ordered = step(
        SortNode(type="sort", id="sorted", config_version=1, config=SortConfig(column="sales")), renamed, {}, LIMITS
    )
    assert ordered.view.dimensions == ("region",)
    assert ordered.view.measures == {"sales"}
    with pytest.raises(ValueError, match="分析"):
        step(
            SqlNode(type="sql", id="sql", config_version=1, config=SqlConfig(sql="select avg(region) from dataset")),
            ordered,
            {},
            LIMITS,
        )


def test_forbidden_constants_and_imports() -> None:
    with pytest.raises(ValueError, match="不允许筛选"):
        step(
            FilterNode(
                id="name",
                type="filter",
                config_version=1,
                config=ConditionConfig(column="department_name", value="张三"),
            ),
            source(5),
            {},
            LIMITS,
        )
    for module in ("os", "socket", "pathlib", "ctypes", "builtins", "importlib", "io", "subprocess"):
        with pytest.raises(ValueError, match="Python"):
            compute(f"import {module}\ndef compute(df): return 1", pl.DataFrame(), [], set(), True, LIMITS)


def test_node_custom_label_validation_privacy_and_lineage() -> None:
    from uuid import uuid4

    from pydantic import ValidationError

    from app.core.errors import AppError
    from app.engine.analytics.execution import lineage
    from app.engine.analytics.plan import Edge, Plan
    from app.modules.analysis.schemas import DraftNode
    from app.modules.analysis.validation import check_constants

    ds_id = uuid4()
    # 合法别名自动裁剪首尾空白，空白字符串归一化为 None
    plan = Plan.model_validate(
        {
            "schema_version": 2,
            "nodes": [
                {
                    "id": "root",
                    "type": "dataset",
                    "config_version": 1,
                    "label": "  华东销售数据  ",
                    "config": {"dataset_id": str(ds_id)},
                },
                {"id": "out", "type": "output", "config_version": 1, "label": "   ", "config": {"display": "table"}},
            ],
            "edges": [
                {
                    "id": "e1",
                    "source": "root",
                    "source_port": "output",
                    "target": "out",
                    "target_port": "main",
                    "ordinal": 0,
                }
            ],
        }
    )
    assert plan.nodes[0].label == "华东销售数据"
    assert plan.nodes[1].label is None
    check_constants(plan, [], "常规分析")

    # 修改别名不影响执行血缘（不触发无关代码重签）
    renamed = Plan.model_validate(
        {
            "schema_version": 2,
            "nodes": [
                {
                    "id": "root",
                    "type": "dataset",
                    "config_version": 1,
                    "label": "已改名入口",
                    "config": {"dataset_id": str(ds_id)},
                },
                {
                    "id": "out",
                    "type": "output",
                    "config_version": 1,
                    "label": "最终报表",
                    "config": {"display": "table"},
                },
            ],
            "edges": [
                Edge(
                    id="e1", source="root", source_port="output", target="out", target_port="main", ordinal=0
                ).model_dump()
            ],
        }
    )
    assert lineage(plan, [], "out") == lineage(renamed, [], "out")

    # 超过 40 字符拒绝（Plan 与 DraftNode 同步约束）
    with pytest.raises(ValidationError):
        DraftNode.model_validate({"id": "n1", "type": "output", "config_version": 1, "label": "a" * 41, "config": {}})
    with pytest.raises(ValidationError):
        Plan.model_validate(
            {
                "schema_version": 2,
                "nodes": [
                    {
                        "id": "root",
                        "type": "dataset",
                        "config_version": 1,
                        "label": "超" * 41,
                        "config": {"dataset_id": str(ds_id)},
                    }
                ],
                "edges": [],
            }
        )

    # 别名内嵌入手机号或邮箱常量被 check_constants 拦截
    for bad_label in ("联系 13800138000", "owner@example.com"):
        bad_plan = Plan.model_validate(
            {
                "schema_version": 2,
                "nodes": [
                    {
                        "id": "root",
                        "type": "dataset",
                        "config_version": 1,
                        "label": bad_label,
                        "config": {"dataset_id": str(ds_id)},
                    }
                ],
                "edges": [],
            }
        )
        with pytest.raises(AppError, match="个人信息常量"):
            check_constants(bad_plan, [], "常规分析")
