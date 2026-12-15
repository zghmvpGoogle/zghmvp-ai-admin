"""结构化节点计算依据（NodeEvidence）纯函数与执行链路单元测试（P1-07 / #314）。"""

import asyncio
import json
from dataclasses import replace
from uuid import uuid4

import polars as pl
import pytest

from app.engine.analytics.graph import PlanGraph
from app.engine.analytics.nodes import (
    AggregateConfig,
    AggregateNode,
    ChartConfig,
    ChartNode,
    ConditionConfig,
    DatasetConfig,
    DatasetNode,
    ExcelConfig,
    ExcelNode,
    FilterNode,
    FormulaConfig,
    FormulaNode,
    JoinConfig,
    JoinNode,
    Measure,
    PythonConfig,
    PythonNode,
    SplitNode,
    SqlConfig,
    SqlNode,
    UnionConfig,
    UnionNode,
)
from app.engine.analytics.plan import Edge, Plan, State, digest
from app.engine.analytics.processing import DeduplicateConfig, DeduplicateNode
from app.engine.analytics.sandbox import ROW_DEPARTMENT, Limits, View
from app.modules.analysis import validation
from app.modules.analysis.node_evidence import (
    EvidenceContext,
    build_node_evidence,
    build_source_version_ref,
)
from app.modules.analysis.schemas import Run
from tests.unit.test_analysis_combine import execution_for
from tests.unit.test_analysis_plan import AGG, LIMITS, source

DOMAIN = uuid4()


def _edge(src: str, dst: str, *, src_port: str = "output", dst_port: str = "main", ordinal: int = 0) -> Edge:
    return Edge(
        id=f"e_{src}_{dst}_{dst_port}_{ordinal}",
        source=src,
        source_port=src_port,
        target=dst,
        target_port=dst_port,
        ordinal=ordinal,
    )


def _golden_frame(*, reversed_columns: bool = False) -> pl.DataFrame:
    data = {
        "collect_id": ["R1", "R2", "R1", "R3"],
        "store": ["甲", "甲", "甲", "乙"],
        "price": [10.0, 20.0, 10.0, 30.0],
        ROW_DEPARTMENT: ["scope:market"] * 4,
    }
    if reversed_columns:
        data = {
            "price": data["price"],
            "store": data["store"],
            "collect_id": data["collect_id"],
            ROW_DEPARTMENT: data[ROW_DEPARTMENT],
        }
    return pl.DataFrame(data)


def test_dual_branch_golden_node_evidence_and_zero_raw_row_leak() -> None:
    """金标准双分支 + 公式 + SQL + Python + 图表：行数变化、来源版本、SHA-256 精确且无业务行泄露。"""
    ds_id = uuid4()
    src = DatasetNode(id="src", type="dataset", config_version=1, config=DatasetConfig(dataset_id=ds_id))
    dedup = DeduplicateNode(
        id="dedup",
        type="deduplicate",
        config_version=1,
        config=DeduplicateConfig(keys=["collect_id"], order_by="price", descending=False),
    )
    rec_agg = AggregateNode(
        id="rec_agg",
        type="aggregate",
        config_version=1,
        config=AggregateConfig(
            groups=[],
            measures=[
                Measure(op="count", column=None, alias="cnt"),
                Measure(op="sum", column="price", alias="total_price"),
                Measure(op="avg", column="price", alias="record_avg"),
            ],
        ),
    )
    by_store = AggregateNode(
        id="by_store",
        type="aggregate",
        config_version=1,
        config=AggregateConfig(
            groups=["store"],
            measures=[Measure(op="avg", column="price", alias="store_avg")],
        ),
    )
    eq_agg = AggregateNode(
        id="eq_agg",
        type="aggregate",
        config_version=1,
        config=AggregateConfig(
            groups=[],
            measures=[Measure(op="avg", column="store_avg", alias="equal_weight_avg")],
        ),
    )
    formula = FormulaNode(
        id="tax_formula",
        type="formula",
        config_version=1,
        config=FormulaConfig(alias="taxed_price", expression="price * 1.13"),
    )
    sql_text = 'SELECT avg("price") FROM dataset'
    sql_node = SqlNode(id="sql_check", type="sql", config_version=1, config=SqlConfig(sql=sql_text))
    py_code = 'def compute(df):\n    return df.with_columns((pl.col("price") * 1.13).alias("py_taxed"))'
    py_node = PythonNode(
        id="py_calc",
        type="python",
        config_version=1,
        config=PythonConfig(code=py_code, code_source="user", groups=[]),
    )
    chart_node = ChartNode(
        id="store_chart",
        type="chart",
        config_version=1,
        config=ChartConfig(chart_type="bar", axis="store", measures=["store_avg"]),
    )

    plan = Plan(
        schema_version=2,
        nodes=[src, dedup, rec_agg, by_store, eq_agg, formula, sql_node, py_node, chart_node],
        edges=[
            _edge("src", "dedup"),
            _edge("dedup", "rec_agg"),
            _edge("dedup", "by_store"),
            _edge("by_store", "eq_agg"),
            _edge("dedup", "tax_formula"),
            _edge("dedup", "sql_check"),
            _edge("dedup", "py_calc"),
            _edge("by_store", "store_chart"),
        ],
    )
    view = View(
        "dataset",
        _golden_frame(),
        frozenset({"price"}),
        ("collect_id", "store"),
        None,
        DOMAIN,
        ROW_DEPARTMENT,
        frozenset({"scope:market"}),
    )
    views = {ds_id: view}
    run_id = uuid4()
    source_ref = build_source_version_ref(
        dataset_id=ds_id,
        name="门店采集持久文件集",
        kind="file",
        version=3,
        input_version=2,
    )
    ev_ctx = EvidenceContext(
        run_id=str(run_id),
        execution_mode="full",
        source_refs={ds_id: source_ref},
    )

    result = asyncio.run(
        validation.evaluate(
            PlanGraph(plan),
            [],
            Run(run_id=run_id, version=1),
            views,
            LIMITS,
            False,
            [],
            execution=execution_for(views),
            evidence_context=ev_ctx,
        )
    )
    by_id = {n.node_id: n for n in result.nodes}

    assert by_id["rec_agg"].rows == [{"cnt": 3, "total_price": pytest.approx(60.0), "record_avg": pytest.approx(20.0)}]
    assert sorted(by_id["by_store"].rows, key=lambda r: str(r["store"])) == [
        {"store": "乙", "store_avg": pytest.approx(30.0)},
        {"store": "甲", "store_avg": pytest.approx(15.0)},
    ]
    assert by_id["eq_agg"].rows == [{"equal_weight_avg": pytest.approx(22.5)}]
    assert by_id["sql_check"].rows == [{"metric_0": pytest.approx(20.0)}]

    # 校验全部节点的核查依据
    for node_id, node_res in by_id.items():
        ev = node_res.node_evidence
        assert ev is not None, f"{node_id} 缺少 node_evidence"
        assert ev.run_id == str(run_id)
        assert ev.node_id == node_id
        assert ev.execution_mode == "full"
        assert ev.is_sample is False
        assert ev.sample_limitation is None
        assert ev.truncated is False
        assert len(ev.source_versions) == 1
        assert ev.source_versions[0].dataset_id == ds_id
        assert ev.source_versions[0].input_version == 2
        assert ev.source_versions[0].snapshot_reproducible is True
        # 严格禁止在核查依据中写入任何原始行值
        dumped = json.dumps(ev.model_dump(mode="json"), ensure_ascii=False)
        for forbidden in ("R1", "R2", "R3", "甲", "乙"):
            assert forbidden not in dumped

    assert by_id["src"].node_evidence is not None
    assert by_id["src"].node_evidence.input_row_counts == {}
    assert by_id["src"].node_evidence.output_row_count == 4
    assert by_id["src"].node_evidence.row_delta is None

    assert by_id["dedup"].node_evidence is not None
    assert by_id["dedup"].node_evidence.input_row_counts == {"main": 4}
    assert by_id["dedup"].node_evidence.output_row_count == 3
    assert by_id["dedup"].node_evidence.row_delta == -1
    assert any("collect_id" in item for item in by_id["dedup"].node_evidence.formula_or_metric_summary)

    assert by_id["rec_agg"].node_evidence is not None
    assert by_id["rec_agg"].node_evidence.input_row_counts == {"main": 3}
    assert by_id["rec_agg"].node_evidence.output_row_count == 1
    assert by_id["rec_agg"].node_evidence.row_delta == -2

    assert by_id["by_store"].node_evidence is not None
    assert by_id["by_store"].node_evidence.input_row_counts == {"main": 3}
    assert by_id["by_store"].node_evidence.output_row_count == 2
    assert by_id["by_store"].node_evidence.row_delta == -1

    assert by_id["eq_agg"].node_evidence is not None
    assert by_id["eq_agg"].node_evidence.input_row_counts == {"main": 2}
    assert by_id["eq_agg"].node_evidence.output_row_count == 1
    assert by_id["eq_agg"].node_evidence.row_delta == -1

    assert by_id["tax_formula"].node_evidence is not None
    assert by_id["tax_formula"].node_evidence.input_row_counts == {"main": 3}
    assert by_id["tax_formula"].node_evidence.output_row_count == 3
    assert by_id["tax_formula"].node_evidence.row_delta == 0
    assert any("price * 1.13" in item for item in by_id["tax_formula"].node_evidence.formula_or_metric_summary)

    assert by_id["sql_check"].node_evidence is not None
    assert by_id["sql_check"].node_evidence.input_row_counts == {"main": 3}
    assert by_id["sql_check"].node_evidence.output_row_count == 1
    assert any(digest(sql_text) in item for item in by_id["sql_check"].node_evidence.formula_or_metric_summary)

    assert by_id["py_calc"].node_evidence is not None
    assert by_id["py_calc"].node_evidence.input_row_counts == {"main": 3}
    assert by_id["py_calc"].node_evidence.output_row_count == 3
    assert by_id["py_calc"].node_evidence.row_delta == 0
    assert any(digest(py_code) in item for item in by_id["py_calc"].node_evidence.formula_or_metric_summary)

    assert by_id["store_chart"].node_evidence is not None
    assert by_id["store_chart"].node_evidence.input_row_counts == {"main": 2}
    assert by_id["store_chart"].node_evidence.output_row_count == 2
    assert by_id["store_chart"].node_evidence.row_delta == 0


def test_full_run_truncation_distinguishes_total_vs_displayed_rows() -> None:
    """全量计算超过 50 行明细展示上限时，output_row_count 必须记录底层全量行数并标明样本展示局限。"""
    ds_id = uuid4()
    src = DatasetNode(id="src", type="dataset", config_version=1, config=DatasetConfig(dataset_id=ds_id))
    plan = Plan(schema_version=2, nodes=[src], edges=[])
    frame = pl.DataFrame(
        {
            "store": [f"S{i}" for i in range(72)],
            "price": [float(i + 1) for i in range(72)],
            ROW_DEPARTMENT: ["scope:ext"] * 72,
        }
    )
    view = View(
        "dataset", frame, frozenset({"price"}), ("store",), None, DOMAIN, ROW_DEPARTMENT, frozenset({"scope:ext"})
    )
    views = {ds_id: view}
    run_id = uuid4()
    ev_ctx = EvidenceContext(
        run_id=str(run_id),
        execution_mode="full",
        source_refs={
            ds_id: build_source_version_ref(
                dataset_id=ds_id, name="实时市场库表", kind="external", version=1, input_version=None
            )
        },
    )
    result = asyncio.run(
        validation.evaluate(
            PlanGraph(plan),
            [],
            Run(run_id=run_id, version=1),
            views,
            LIMITS,
            False,
            [],
            execution=execution_for(views),
            evidence_context=ev_ctx,
        )
    )
    node = result.nodes[0]
    assert len(node.rows) == 50
    assert node.row_count == 72
    assert node.truncated is True
    ev = node.node_evidence
    assert ev is not None
    assert ev.execution_mode == "full"
    assert ev.output_row_count == 72
    assert ev.truncated is True
    assert ev.is_sample is True
    assert ev.sample_limitation is not None
    assert "72" in ev.sample_limitation
    assert "50" in ev.sample_limitation
    assert ev.source_versions[0].snapshot_reproducible is False
    assert ev.source_versions[0].reproducibility_note is not None


def test_sample_preview_and_schema_only_modes() -> None:
    """样本预览强制标记 sample_preview / is_sample=True / sample_limitation；结构推导固定为 schema_only。"""
    ds_id = uuid4()
    src = DatasetNode(id="src", type="dataset", config_version=1, config=DatasetConfig(dataset_id=ds_id))
    plan = Plan(schema_version=2, nodes=[src], edges=[])
    frame = _golden_frame().head(2)
    view = View(
        "dataset",
        frame,
        frozenset({"price"}),
        ("collect_id", "store"),
        None,
        DOMAIN,
        ROW_DEPARTMENT,
        frozenset({"scope:market"}),
    )
    graph = PlanGraph(plan)
    graph.validate({ds_id: view}, [], {}, LIMITS)
    state = State(view, row_count=2)

    preview_ctx = EvidenceContext(
        run_id="run-preview",
        execution_mode="sample_preview",
        source_refs={
            ds_id: build_source_version_ref(dataset_id=ds_id, name="市场集", kind="file", version=1, input_version=1)
        },
        sample_size=2,
        source_full_counts={ds_id: 4},
    )
    preview_ev = build_node_evidence(
        graph=graph,
        node=src,
        port="output",
        state=state,
        output_columns=["collect_id", "store", "price"],
        display_row_count=2,
        limits=LIMITS,
        upstream_counts={},
        context=preview_ctx,
    )
    assert preview_ev.execution_mode == "sample_preview"
    assert preview_ev.is_sample is True
    assert preview_ev.sample_limitation is not None
    assert "不可作为全量结论" in preview_ev.sample_limitation
    assert preview_ev.input_row_counts == {"source": 4}
    assert preview_ev.output_row_count == 2
    assert preview_ev.row_delta == -2
    assert preview_ev.truncated is True

    schema_ctx = EvidenceContext(run_id="run-schema", execution_mode="schema_only", source_refs=preview_ctx.source_refs)
    schema_ev = build_node_evidence(
        graph=graph,
        node=src,
        port="output",
        state=State(replace(view, frame=view.frame.clear())),
        output_columns=["collect_id", "store", "price"],
        display_row_count=0,
        limits=LIMITS,
        upstream_counts={},
        context=schema_ctx,
    )
    assert schema_ev.execution_mode == "schema_only"
    assert schema_ev.is_sample is False
    assert schema_ev.sample_limitation is None
    assert schema_ev.output_row_count == 0
    assert schema_ev.input_row_counts == {}
    assert schema_ev.row_delta is None


def test_person_detail_and_suppressed_aggregate_never_expose_row_counts() -> None:
    """涉人明细与小样本隐藏结果绝不通过 NodeEvidence 泄露真实输入或输出行数。"""
    ds_id = uuid4()
    src = DatasetNode(id="src", type="dataset", config_version=1, config=DatasetConfig(dataset_id=ds_id))
    plan = Plan(schema_version=2, nodes=[src, AGG], edges=[_edge("src", "agg")])
    person_state = source(3)  # 小组人数 3 < 5，将触发互补隐藏
    views = {ds_id: person_state.view}
    run_id = uuid4()
    ev_ctx = EvidenceContext(
        run_id=str(run_id),
        execution_mode="full",
        source_refs={
            ds_id: build_source_version_ref(
                dataset_id=ds_id, name="员工表", kind="employees", version=1, input_version=None
            )
        },
    )
    result = asyncio.run(
        validation.evaluate(
            PlanGraph(plan),
            [],
            Run(run_id=run_id, version=1),
            views,
            LIMITS,
            False,
            [],
            execution=execution_for(views),
            evidence_context=ev_ctx,
        )
    )
    by_id = {n.node_id: n for n in result.nodes}
    src_ev = by_id["src"].node_evidence
    agg_ev = by_id["agg"].node_evidence
    assert src_ev is not None
    assert agg_ev is not None
    assert src_ev.execution_mode == "schema_only"
    assert src_ev.output_row_count == 0
    assert src_ev.input_row_counts == {}
    assert by_id["agg"].suppressed is True
    assert agg_ev.output_row_count == 0
    assert agg_ev.input_row_counts == {}
    assert agg_ev.row_delta is None


def test_multi_input_union_join_filter_split_and_excel_source_evidence() -> None:
    """覆盖追加合并、关联、筛选参数不泄露值、分流与零落盘临时 Excel 来源提示。"""
    excel_a = ExcelNode(
        id="xls_a",
        type="excel",
        config_version=1,
        label="本地表A",
        config=ExcelConfig(columns={"store": "dimension", "price": "measure"}),
    )
    excel_b = ExcelNode(
        id="xls_b",
        type="excel",
        config_version=1,
        label="本地表B",
        config=ExcelConfig(columns={"store": "dimension", "price": "measure"}),
    )
    union = UnionNode(id="u", type="union", config_version=1, config=UnionConfig())
    flt = FilterNode(
        id="flt",
        type="filter",
        config_version=1,
        config=ConditionConfig(column="store", op="eq", parameter="target_store"),
    )
    split = SplitNode(
        id="sp",
        type="split",
        config_version=1,
        config=ConditionConfig(column="price", op="ge", value=20),
    )
    join = JoinNode(
        id="jn",
        type="join",
        config_version=1,
        config=JoinConfig(left_key="store", right_key="store", how="left"),
    )
    plan = Plan(
        schema_version=2,
        nodes=[excel_a, excel_b, union, flt, split, join],
        edges=[
            _edge("xls_a", "u", dst_port="main", ordinal=0),
            _edge("xls_b", "u", dst_port="main", ordinal=1),
            _edge("u", "flt"),
            _edge("flt", "sp"),
            _edge("sp", "jn", src_port="matched", dst_port="left"),
            _edge("xls_b", "jn", dst_port="right"),
        ],
    )
    graph = PlanGraph(plan)
    empty_view = View(
        "dataset",
        pl.DataFrame({"store": ["甲"], "price": [25.0], ROW_DEPARTMENT: ["local"]}),
        frozenset({"price"}),
        ("store",),
        None,
        DOMAIN,
        ROW_DEPARTMENT,
        frozenset({"local"}),
    )
    ctx = EvidenceContext(run_id="run-multi", execution_mode="full", source_refs={})

    union_ev = build_node_evidence(
        graph=graph,
        node=union,
        port="output",
        state=State(empty_view, row_count=5),
        output_columns=["store", "price"],
        display_row_count=5,
        limits=Limits(5, 256, 1, 5, 100),
        upstream_counts={("xls_a", "output"): 2, ("xls_b", "output"): 3},
        context=ctx,
    )
    assert union_ev.input_row_counts == {"main[0]": 2, "main[1]": 3}
    assert union_ev.output_row_count == 5
    assert union_ev.row_delta == 0
    assert len(union_ev.source_versions) == 2
    assert all(ref.kind == "excel" and ref.snapshot_reproducible is False for ref in union_ev.source_versions)

    flt_ev = build_node_evidence(
        graph=graph,
        node=flt,
        port="output",
        state=State(empty_view, row_count=2),
        output_columns=["store", "price"],
        display_row_count=2,
        limits=LIMITS,
        upstream_counts={("u", "output"): 5},
        context=ctx,
    )
    assert flt_ev.row_delta == -3
    assert any("参数(target_store)" in item for item in flt_ev.formula_or_metric_summary)

    join_ev = build_node_evidence(
        graph=graph,
        node=join,
        port="output",
        state=State(empty_view, row_count=2),
        output_columns=["store", "price"],
        display_row_count=2,
        limits=LIMITS,
        upstream_counts={("sp", "matched"): 2, ("xls_b", "output"): 3},
        context=ctx,
    )
    assert join_ev.input_row_counts == {"left": 2, "right": 3}
    assert join_ev.row_delta == 0
