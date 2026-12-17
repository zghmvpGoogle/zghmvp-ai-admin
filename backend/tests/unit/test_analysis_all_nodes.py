"""全节点端到端验证测试：覆盖目录中注册的全部 38 种分析节点。

每次新增节点类型时，若本文件未覆盖该节点，完整性守护用例会自动失败。
"""

from __future__ import annotations

import io
from datetime import UTC, date, datetime
from unittest.mock import Mock
from uuid import UUID, uuid4
from zipfile import ZipFile

import polars as pl
import pytest
from openpyxl import Workbook

from app.auth import TenantContext
from app.core.secret_box import SecretBox, generate_encryption_key
from app.engine.analytics.excel import Selection, parse
from app.engine.analytics.execution import Execution
from app.engine.analytics.graph import Address, PlanGraph
from app.engine.analytics.isolated_plan import run as run_isolated
from app.engine.analytics.isolation import Job
from app.engine.analytics.nodes import (
    LOCAL_EXCEL_DEPARTMENT,
    LOCAL_EXCEL_DOMAIN,
    ExcelNode,
    Scalar,
    registry,
)
from app.engine.analytics.plan import Parameter, Plan, State
from app.engine.analytics.sandbox import DEPARTMENT_MATCH, ROW_DEPARTMENT, Limits, View
from app.modules.analysis.excel import Binding, consume, preview, schema_digest
from app.modules.analysis.schemas import Classification, ExcelInspection, ExcelSelectedColumn

DOMAIN = uuid4()
LIMITS = Limits(timeout_seconds=10, memory_mb=256, threads=1, threshold=5, max_rows=500)
SCOPE = frozenset({"dept_a", "dept_b"})

# 显式列出本文件验证的全部节点类型，并与 registry 动态比对。
COVERED_NODE_TYPES = frozenset(
    {
        "dataset",
        "excel",
        "filter",
        "split",
        "join",
        "union",
        "lookup",
        "org_match",
        "aggregate",
        "post_calc",
        "select_rename",
        "sort",
        "trim",
        "convert_type",
        "missing_values",
        "validate_unique",
        "deduplicate",
        "clean",
        "drop_empty",
        "split_merge_columns",
        "standardize",
        "window_stats",
        "cohort_retention",
        "hypothesis_test",
        "anova_test",
        "weighted_stats",
        "crosstab_analysis",
        "ml_cluster",
        "ml_supervised",
        "anomaly_detect",
        "ts_forecast",
        "association_rules",
        "subflow",
        "formula",
        "sql",
        "python",
        "output",
        "chart",
    }
)


def _edge(
    source: str,
    target: str,
    *,
    source_port: str = "output",
    target_port: str = "main",
    ordinal: int = 0,
) -> dict[str, object]:
    return {
        "id": f"e_{source}_{source_port}_{target}_{target_port}_{ordinal}",
        "source": source,
        "source_port": source_port,
        "target": target,
        "target_port": target_port,
        "ordinal": ordinal,
    }


def _run_graph(
    plan: Plan,
    views: dict[UUID, View],
    *,
    params: list[Parameter] | None = None,
    values: dict[str, Scalar] | None = None,
    target: str | None = None,
    port: str | None = None,
    org_lookups: dict[str, pl.DataFrame] | None = None,
) -> tuple[PlanGraph, dict[Address, State]]:
    graph = PlanGraph(plan, target=target)
    graph.validate(views, params or [], values, LIMITS, org_lookups=org_lookups)
    assert not graph.issues, f"图校验失败: {graph.issues}"
    execution = Execution(
        tenant=uuid4(),
        account=uuid4(),
        employee=uuid4(),
        policy=1,
        config=(1, 1),
        dataset_versions=dict.fromkeys(views, 1),
        views=views,
        values=values or {},
        threshold=LIMITS.threshold,
        mode="run",
        org_lookups=org_lookups,
    )
    outputs = run_isolated(Job(LIMITS), graph, views, execution.scope, port, lambda *_: None, org_lookups=org_lookups)
    return graph, outputs


def _rows(outputs: dict[Address, State], node_id: str, port: str = "output") -> list[dict[str, object]]:
    return outputs[node_id, port].visible(False).to_dicts()


def _build_excel_view(node_id: str) -> tuple[dict[str, Classification], View]:
    """用真实 ZIP 目录项构建纯自由本地工作簿（原生中文字段，无部门列），走完 parse/preview/consume。"""
    book = Workbook()
    sheet = book.worksheets[0]
    sheet.title = "台账"
    # 包含尾部空列、文本首尾空白、日期字符串、待去重行和可填零数值
    sheet.append(["项目", "区域", "业务日期", "金额", "奖金", None])
    sheet.append(["  项目A ", "华东", "2026-01-15", 100, 10, None])
    sheet.append(["项目A", "华东", "2026-01-15", 250, 20, None])  # 同键较高值，去重后应保留
    sheet.append([" 项目B  ", "华东", "2026-02-20", 150, None, None])
    sheet.append(["项目C", "华南", "2026-03-10", 300, 30, None])
    sheet.append(["项目D", "华南", "2026-03-18", 80, 5, None])
    raw = io.BytesIO()
    book.save(raw)

    # 模拟 Microsoft Excel / WPS / Numbers 生成的 0 字节目录项
    repacked = io.BytesIO()
    with ZipFile(io.BytesIO(raw.getvalue()), "r") as src, ZipFile(repacked, "w") as dst:
        for directory in (
            "_rels/",
            "docProps/",
            "xl/",
            "xl/_rels/",
            "xl/theme/",
            "xl/worksheets/",
            "xl/worksheets/_rels/",
        ):
            dst.writestr(directory, b"")
        for info in src.infolist():
            dst.writestr(info, src.read(info))

    layout, raw_frame = parse(repacked.getvalue(), Selection(sheet="台账", header=1, rows=100))
    assert layout.headers == ["项目", "区域", "业务日期", "金额", "奖金"]

    ctx = Mock(spec=TenantContext, tenant_id=uuid4(), employee_id=uuid4(), session_id=uuid4(), session_version=1)
    ctx.require_human_account_id.return_value = uuid4()
    fields: dict[str, Classification] = {
        "项目": "dimension",
        "区域": "dimension",
        "业务日期": "dimension",
        "金额": "measure",
        "奖金": "measure",
    }
    binding = Binding(uuid4(), node_id, schema_digest(fields))
    box = SecretBox(generate_encryption_key())
    now = datetime.now(UTC)
    payload = ExcelInspection(
        run_id=binding.run,
        node_id=node_id,
        xlsx="unused",
        sheet="台账",
        selected_columns=[
            ExcelSelectedColumn(index=1, name="项目", kind="dimension"),
            ExcelSelectedColumn(index=2, name="区域", kind="dimension"),
            ExcelSelectedColumn(index=3, name="业务日期", kind="dimension"),
            ExcelSelectedColumn(index=4, name="金额", kind="measure"),
            ExcelSelectedColumn(index=5, name="奖金", kind="measure"),
        ],
    )
    checked = preview(ctx, payload, layout, raw_frame, box, lambda: now)
    assert checked.ticket
    assert checked.count == 5
    consumed = consume(ctx, binding, checked.ticket, fields, LIMITS, box, lambda: now)
    view = View(
        name="dataset",
        frame=consumed,
        measures=frozenset({"金额", "奖金"}),
        dimensions=("项目", "区域", "业务日期"),
        person_key=None,
        department_domain=LOCAL_EXCEL_DOMAIN,
        department_identity=ROW_DEPARTMENT,
        authorized_departments=frozenset({LOCAL_EXCEL_DEPARTMENT}),
    )
    return fields, view


def test_registry_coverage_is_complete() -> None:
    from typing import get_args

    from app.ai.analysis import NodeKind
    from app.modules.analysis.autonomous_service import _VALID_NODE_KINDS

    registered = {spec.type for spec in registry.specs(manage=True, author=True)}
    assert registered == COVERED_NODE_TYPES, (
        f"全节点验证集合与注册表不一致：缺少 {registered - COVERED_NODE_TYPES}，多余 {COVERED_NODE_TYPES - registered}"
    )
    ai_node_kinds = set(get_args(NodeKind.__value__))
    assert registered == ai_node_kinds, (
        f"AI 封闭词表 NodeKind 与注册表不一致：缺少 {registered - ai_node_kinds}，多余 {ai_node_kinds - registered}"
    )
    assert registered == set(_VALID_NODE_KINDS), (
        f"自主分析 _VALID_NODE_KINDS 与注册表不一致：缺少 {registered - set(_VALID_NODE_KINDS)}"
    )


def test_non_personal_pipeline_covers_excel_processing_combine_calc_code_and_display() -> None:
    """单张真实 DAG 端到端验证全部 20 种非涉人可用节点（含原生中文字段名全链路验证）。"""
    excel_cols, excel_view = _build_excel_view("src_excel")
    excel_node = ExcelNode(type="excel", id="src_excel", config_version=1, config={"columns": excel_cols})
    budget_excel = ExcelNode(
        type="excel",
        id="src_budget",
        config_version=1,
        config={"columns": {"项目": "dimension", "预算": "measure"}},
    )

    budget_view = View(
        name="dataset",
        frame=pl.DataFrame(
            {
                "项目": ["项目A", "项目B", "项目C", "项目D"],
                "预算": [500.0, 200.0, 400.0, 100.0],
                ROW_DEPARTMENT: [LOCAL_EXCEL_DEPARTMENT] * 4,
            }
        ),
        measures=frozenset({"预算"}),
        dimensions=("项目",),
        person_key=None,
        department_domain=LOCAL_EXCEL_DOMAIN,
        department_identity=ROW_DEPARTMENT,
        authorized_departments=frozenset({LOCAL_EXCEL_DEPARTMENT}),
    )

    nodes: list[dict[str, object]] = [
        # 1. excel（双本地表格源，原生中文字段）
        excel_node.model_dump(mode="python"),
        budget_excel.model_dump(mode="python"),
        # 2. trim
        {"type": "trim", "id": "n_trim", "config_version": 1, "config": {"column": "项目", "side": "both"}},
        # 3. convert_type
        {
            "type": "convert_type",
            "id": "n_convert",
            "config_version": 1,
            "config": {"column": "业务日期", "target": "date", "date_format": "iso"},
        },
        # 4. missing_values
        {
            "type": "missing_values",
            "id": "n_missing",
            "config_version": 1,
            "config": {"column": "奖金", "action": "zero"},
        },
        # 5. deduplicate
        {
            "type": "deduplicate",
            "id": "n_dedup",
            "config_version": 1,
            "config": {"keys": ["项目"], "order_by": "金额", "descending": True},
        },
        # 6. validate_unique
        {
            "type": "validate_unique",
            "id": "n_unique",
            "config_version": 1,
            "config": {"keys": ["项目"]},
        },
        # 7. filter (数值字面量筛选：保留 金额 >= 100，去掉 项目D=80)
        {
            "type": "filter",
            "id": "n_filter",
            "config_version": 1,
            "config": {"column": "金额", "op": "ge", "value": 100},
        },
        # 8. split (按 金额 >= 200 分流到 matched / unmatched)
        {
            "type": "split",
            "id": "n_split",
            "config_version": 1,
            "config": {"column": "金额", "op": "ge", "value": 200},
        },
        # 9. union (把 matched 与 unmatched 严格追加回全量)
        {"type": "union", "id": "n_union", "config_version": 1, "config": {}},
        # 10. join (两份本地表格关联预算表)
        {
            "type": "join",
            "id": "n_join",
            "config_version": 1,
            "config": {"left_key": "项目", "right_key": "项目", "how": "inner"},
        },
        # 11. formula (原生中文字段公式计算)
        {
            "type": "formula",
            "id": "n_formula",
            "config_version": 1,
            "config": {"alias": "实付总额", "expression": "金额 + 奖金"},
        },
        # 12. aggregate (按中文区域汇总)
        {
            "type": "aggregate",
            "id": "n_agg",
            "config_version": 1,
            "config": {
                "groups": ["区域"],
                "measures": [
                    {"op": "sum", "column": "实付总额", "alias": "实付合计"},
                    {"op": "sum", "column": "预算", "alias": "预算合计"},
                    {"op": "count", "column": None, "alias": "项目数"},
                    {"op": "avg", "column": "金额", "alias": "平均金额"},
                ],
                "display": "table",
            },
        },
        # 13. post_calc (计算执行比值)
        {
            "type": "post_calc",
            "id": "n_ratio",
            "config_version": 1,
            "config": {"numerator": "实付合计", "denominator": "预算合计", "alias": "执行率"},
        },
        # 14. select_rename (选列与改名)
        {
            "type": "select_rename",
            "id": "n_select",
            "config_version": 1,
            "config": {
                "columns": {
                    "区域": "大区",
                    "实付合计": "实付汇总",
                    "执行率": "达成比",
                    "项目数": "条目数",
                }
            },
        },
        # 15. sort (按 实付汇总 降序)
        {
            "type": "sort",
            "id": "n_sort",
            "config_version": 1,
            "config": {"column": "实付汇总", "descending": True},
        },
        # 16. output (表格 / 透视表 / 图表展示)
        {"type": "output", "id": "n_output_table", "config_version": 1, "config": {"display": "table"}},
        {"type": "output", "id": "n_output_pivot", "config_version": 1, "config": {"display": "pivot"}},
        {"type": "output", "id": "n_output_chart", "config_version": 1, "config": {"display": "chart"}},
        # 17. chart (柱状图 / 饼图 / 表格)
        {
            "type": "chart",
            "id": "n_chart_bar",
            "config_version": 1,
            "config": {"chart_type": "bar", "axis": "大区", "measures": ["实付汇总", "达成比"]},
        },
        {
            "type": "chart",
            "id": "n_chart_pie",
            "config_version": 1,
            "config": {"chart_type": "pie", "axis": "大区", "measures": ["实付汇总"]},
        },
        {
            "type": "chart",
            "id": "n_chart_table",
            "config_version": 1,
            "config": {"chart_type": "table", "axis": "大区", "measures": ["实付汇总", "达成比"]},
        },
        # 18. sql (原生中文字段受限聚合 SQL)
        {
            "type": "sql",
            "id": "n_sql",
            "config_version": 1,
            "config": {
                "code_source": "user",
                "sql": 'SELECT "区域", sum("金额"), count(*) FROM dataset GROUP BY "区域"',
            },
        },
        # 19. python (原生中文字段非涉人逐行计算)
        {
            "type": "python",
            "id": "n_python",
            "config_version": 1,
            "config": {
                "code_source": "user",
                "code": 'def compute(df):\n    return df.with_columns((pl.col("金额") * 2).alias("双倍金额"))',
            },
        },
    ]

    edges = [
        _edge("src_excel", "n_trim"),
        _edge("n_trim", "n_convert"),
        _edge("n_convert", "n_missing"),
        _edge("n_missing", "n_dedup"),
        _edge("n_dedup", "n_unique"),
        _edge("n_unique", "n_filter"),
        _edge("n_filter", "n_split"),
        _edge("n_split", "n_union", source_port="matched", target_port="main", ordinal=0),
        _edge("n_split", "n_union", source_port="unmatched", target_port="main", ordinal=1),
        _edge("n_union", "n_join", target_port="left"),
        _edge("src_budget", "n_join", target_port="right"),
        _edge("n_join", "n_formula"),
        _edge("n_formula", "n_agg"),
        _edge("n_agg", "n_ratio"),
        _edge("n_ratio", "n_select"),
        _edge("n_select", "n_sort"),
        _edge("n_sort", "n_output_table"),
        _edge("n_sort", "n_output_pivot"),
        _edge("n_sort", "n_output_chart"),
        _edge("n_sort", "n_chart_bar"),
        _edge("n_sort", "n_chart_pie"),
        _edge("n_sort", "n_chart_table"),
        _edge("n_union", "n_sql"),
        _edge("n_union", "n_python"),
    ]

    plan = Plan.model_validate({"schema_version": 2, "nodes": nodes, "edges": edges})
    views = {excel_node.source_id: excel_view, budget_excel.source_id: budget_view}
    _, cache = _run_graph(plan, views)

    # 校验每个关键节点输出
    dedup_rows = {r["项目"]: r for r in _rows(cache, "n_dedup")}
    assert len(dedup_rows) == 4
    assert dedup_rows["项目A"]["金额"] == 250.0
    assert dedup_rows["项目B"]["奖金"] == 0.0
    assert dedup_rows["项目A"]["业务日期"] == date(2026, 1, 15)

    assert len(_rows(cache, "n_filter")) == 3

    matched_projects = {r["项目"] for r in _rows(cache, "n_split", "matched")}
    unmatched_projects = {r["项目"] for r in _rows(cache, "n_split", "unmatched")}
    assert matched_projects == {"项目A", "项目C"}
    assert unmatched_projects == {"项目B"}

    union_rows = _rows(cache, "n_union")
    assert len(union_rows) == 3
    assert union_rows[-1]["项目"] == "项目B"

    formula_by_project = {r["项目"]: r for r in _rows(cache, "n_formula")}
    assert formula_by_project["项目A"]["实付总额"] == 270.0
    assert formula_by_project["项目B"]["实付总额"] == 150.0
    assert formula_by_project["项目C"]["实付总额"] == 330.0

    sorted_rows = _rows(cache, "n_sort")
    assert [r["大区"] for r in sorted_rows] == ["华东", "华南"]
    assert sorted_rows[0]["实付汇总"] == pytest.approx(420.0)
    assert sorted_rows[0]["达成比"] == pytest.approx(420.0 / 700.0)
    assert sorted_rows[0]["条目数"] == 2
    assert sorted_rows[1]["实付汇总"] == pytest.approx(330.0)
    assert sorted_rows[1]["达成比"] == pytest.approx(330.0 / 400.0)

    assert _rows(cache, "n_output_table") == sorted_rows
    assert _rows(cache, "n_output_pivot") == sorted_rows
    assert _rows(cache, "n_output_chart") == sorted_rows
    assert _rows(cache, "n_chart_bar") == sorted_rows
    assert _rows(cache, "n_chart_pie") == sorted_rows
    assert _rows(cache, "n_chart_table") == sorted_rows

    sql_rows = {r["区域"]: r for r in _rows(cache, "n_sql")}
    assert len(sql_rows) == 2
    assert list(sql_rows["华东"].values())[1:] == [400.0, 2]
    assert list(sql_rows["华南"].values())[1:] == [300.0, 1]

    py_by_project = {r["项目"]: r["双倍金额"] for r in _rows(cache, "n_python")}
    assert py_by_project == {"项目A": 500.0, "项目B": 300.0, "项目C": 600.0}


def test_parameterized_dimension_filter_node() -> None:
    """验证文本维度的配方参数筛选（非硬编码文本）。"""
    ds_id = uuid4()
    view = View(
        name="dataset",
        frame=pl.DataFrame(
            {
                "region": ["华东", "华南", "华东"],
                "amount": [100.0, 200.0, 150.0],
                ROW_DEPARTMENT: ["dept_a", "dept_b", "dept_a"],
            }
        ),
        measures=frozenset({"amount"}),
        dimensions=("region",),
        person_key=None,
        department_domain=DOMAIN,
        department_identity=ROW_DEPARTMENT,
        authorized_departments=SCOPE,
    )
    plan = Plan.model_validate(
        {
            "schema_version": 2,
            "nodes": [
                {"type": "dataset", "id": "src", "config_version": 1, "config": {"dataset_id": ds_id}},
                {
                    "type": "filter",
                    "id": "flt",
                    "config_version": 1,
                    "config": {"column": "region", "op": "eq", "parameter": "target_region"},
                },
            ],
            "edges": [_edge("src", "flt")],
        }
    )
    _, cache = _run_graph(
        plan,
        {ds_id: view},
        params=[Parameter(name="target_region", kind="dimension")],
        values={"target_region": "华东"},
    )
    assert _rows(cache, "flt") == [{"region": "华东", "amount": 100.0}, {"region": "华东", "amount": 150.0}]


def test_personal_pipeline_lookup_protected_aggregate_sql_python_and_chart() -> None:
    """验证涉人主表 + lookup 查维 + 保护汇总（aggregate / sql / python）+ 图表及小群体隐藏。"""
    emp_id = uuid4()
    dim_id = uuid4()

    # 部门甲 5 人（达到阈值 5，可见），部门乙 5 人（达到阈值 5，可见）
    emp_frame = pl.DataFrame(
        {
            "person_id": [f"p{i}" for i in range(10)],
            "department_name": ["销售一部"] * 5 + ["销售二部"] * 5,
            DEPARTMENT_MATCH: ["销售一部"] * 5 + ["销售二部"] * 5,
            "department_key": ["dept_a"] * 5 + ["dept_b"] * 5,
            "score": [80.0] * 5 + [90.0] * 5,
        }
    )
    emp_view = View(
        name="dataset",
        frame=emp_frame,
        measures=frozenset({"score"}),
        dimensions=("department_name",),
        person_key="person_id",
        department_domain=DOMAIN,
        department_identity="department_key",
        authorized_departments=SCOPE,
    )
    dim_view = View(
        name="dataset",
        frame=pl.DataFrame(
            {
                "department_name": ["销售一部", "销售二部"],
                "region_tag": ["华东片区", "华南片区"],
                ROW_DEPARTMENT: ["dept_a", "dept_b"],
            }
        ),
        measures=frozenset(),
        dimensions=("department_name", "region_tag"),
        person_key=None,
        department_domain=DOMAIN,
        department_identity=ROW_DEPARTMENT,
        authorized_departments=SCOPE,
    )

    plan = Plan.model_validate(
        {
            "schema_version": 2,
            "nodes": [
                {"type": "dataset", "id": "src_emp", "config_version": 1, "config": {"dataset_id": emp_id}},
                {"type": "dataset", "id": "src_dim", "config_version": 1, "config": {"dataset_id": dim_id}},
                {
                    "type": "lookup",
                    "id": "n_lookup",
                    "config_version": 1,
                    "config": {"left_key": "department_name", "right_key": "department_name"},
                },
                {
                    "type": "aggregate",
                    "id": "n_agg",
                    "config_version": 1,
                    "config": {
                        "groups": ["department_name", "region_tag"],
                        "measures": [
                            {"op": "distinct_person", "column": None, "alias": "headcount"},
                            {"op": "avg", "column": "score", "alias": "avg_score"},
                        ],
                    },
                },
                {
                    "type": "chart",
                    "id": "n_chart",
                    "config_version": 1,
                    "config": {"chart_type": "line", "axis": "region_tag", "measures": ["headcount", "avg_score"]},
                },
                {
                    "type": "sql",
                    "id": "n_sql",
                    "config_version": 1,
                    "config": {
                        "code_source": "user",
                        "sql": "SELECT department_name, avg(score) FROM dataset GROUP BY department_name",
                    },
                },
                {
                    "type": "python",
                    "id": "n_py",
                    "config_version": 1,
                    "config": {
                        "code_source": "user",
                        "groups": ["department_name"],
                        "code": 'def compute(df):\n    return {"mean_score": df["score"].mean()}',
                    },
                },
            ],
            "edges": [
                _edge("src_emp", "n_lookup", target_port="left"),
                _edge("src_dim", "n_lookup", target_port="right"),
                _edge("n_lookup", "n_agg"),
                _edge("n_agg", "n_chart"),
                _edge("src_emp", "n_sql"),
                _edge("src_emp", "n_py"),
            ],
        }
    )

    _, cache = _run_graph(plan, {emp_id: emp_view, dim_id: dim_view})
    agg_by_tag = {r["region_tag"]: r for r in _rows(cache, "n_agg")}
    assert agg_by_tag == {
        "华东片区": {"department_name": "销售一部", "region_tag": "华东片区", "headcount": 5, "avg_score": 80.0},
        "华南片区": {"department_name": "销售二部", "region_tag": "华南片区", "headcount": 5, "avg_score": 90.0},
    }
    assert {r["region_tag"]: r for r in _rows(cache, "n_chart")} == agg_by_tag

    sql_by_dept = {r["department_name"]: list(r.values())[1] for r in _rows(cache, "n_sql")}
    assert sql_by_dept == {"销售一部": 80.0, "销售二部": 90.0}

    py_by_dept = {r["department_name"]: r["mean_score"] for r in _rows(cache, "n_py")}
    assert py_by_dept == {"销售一部": 80.0, "销售二部": 90.0}


@pytest.mark.parametrize(
    ("node_type", "config"),
    [
        ("filter", {"column": "score", "op": "gt", "value": 60}),
        ("split", {"column": "score", "op": "gt", "value": 60}),
        ("trim", {"column": "department_name", "side": "both"}),
        ("convert_type", {"column": "score", "target": "text"}),
        ("missing_values", {"column": "score", "action": "zero"}),
        ("validate_unique", {"keys": ["department_name"]}),
        ("deduplicate", {"keys": ["department_name"], "order_by": "score", "descending": True}),
        ("chart", {"chart_type": "bar", "axis": "department_name", "measures": ["score"]}),
    ],
)
def test_personal_data_rejects_unprotected_row_and_display_nodes(node_type: str, config: dict[str, object]) -> None:
    """确认涉人主表在保护汇总前禁止逐行整理、筛选、分流与未汇总图表。"""
    emp_id = uuid4()
    emp_view = View(
        name="dataset",
        frame=pl.DataFrame(
            {
                "person_id": [f"p{i}" for i in range(6)],
                "department_name": ["销售一部"] * 6,
                DEPARTMENT_MATCH: ["销售一部"] * 6,
                "department_key": ["dept_a"] * 6,
                "score": [80.0] * 6,
            }
        ),
        measures=frozenset({"score"}),
        dimensions=("department_name",),
        person_key="person_id",
        department_domain=DOMAIN,
        department_identity="department_key",
        authorized_departments=SCOPE,
    )
    plan = Plan.model_validate(
        {
            "schema_version": 2,
            "nodes": [
                {"type": "dataset", "id": "src_emp", "config_version": 1, "config": {"dataset_id": emp_id}},
                {"type": node_type, "id": "target", "config_version": 1, "config": config},
            ],
            "edges": [_edge("src_emp", "target")],
        }
    )
    graph = PlanGraph(plan)
    graph.validate({emp_id: emp_view}, [], None, LIMITS)
    assert graph.issues, f"涉人未保护数据不应允许直接连接 {node_type} 节点"


def test_personal_unprotected_output_never_leaks_rows() -> None:
    """未保护涉人表直连 output 时，运行时绝不输出人员明细行。"""
    emp_id = uuid4()
    emp_view = View(
        name="dataset",
        frame=pl.DataFrame(
            {
                "person_id": [f"p{i}" for i in range(6)],
                "department_name": ["销售一部"] * 6,
                DEPARTMENT_MATCH: ["销售一部"] * 6,
                "department_key": ["dept_a"] * 6,
                "score": [80.0] * 6,
            }
        ),
        measures=frozenset({"score"}),
        dimensions=("department_name",),
        person_key="person_id",
        department_domain=DOMAIN,
        department_identity="department_key",
        authorized_departments=SCOPE,
    )
    plan = Plan.model_validate(
        {
            "schema_version": 2,
            "nodes": [
                {"type": "dataset", "id": "src_emp", "config_version": 1, "config": {"dataset_id": emp_id}},
                {"type": "output", "id": "n_out", "config_version": 1, "config": {"display": "table"}},
            ],
            "edges": [_edge("src_emp", "n_out")],
        }
    )
    _, cache = _run_graph(plan, {emp_id: emp_view})
    assert _rows(cache, "n_out") == []


def test_personal_small_group_hiding_and_combine_rejection() -> None:
    """确认涉人小群体低于阈值时三种保护节点全部隐藏结果，且禁止涉人 join/union。"""
    emp_id = uuid4()
    other_id = uuid4()
    small_emp = View(
        name="dataset",
        frame=pl.DataFrame(
            {
                "person_id": ["p1", "p2", "p3"],
                "department_name": ["销售一部"] * 3,
                DEPARTMENT_MATCH: ["销售一部"] * 3,
                "department_key": ["dept_a"] * 3,
                "score": [80.0, 85.0, 90.0],
            }
        ),
        measures=frozenset({"score"}),
        dimensions=("department_name",),
        person_key="person_id",
        department_domain=DOMAIN,
        department_identity="department_key",
        authorized_departments=SCOPE,
    )
    plan = Plan.model_validate(
        {
            "schema_version": 2,
            "nodes": [
                {"type": "dataset", "id": "src_emp", "config_version": 1, "config": {"dataset_id": emp_id}},
                {
                    "type": "aggregate",
                    "id": "n_agg",
                    "config_version": 1,
                    "config": {
                        "groups": ["department_name"],
                        "measures": [{"op": "distinct_person", "column": None, "alias": "headcount"}],
                    },
                },
                {
                    "type": "sql",
                    "id": "n_sql",
                    "config_version": 1,
                    "config": {
                        "code_source": "user",
                        "sql": "SELECT department_name, avg(score) FROM dataset GROUP BY department_name",
                    },
                },
                {
                    "type": "python",
                    "id": "n_py",
                    "config_version": 1,
                    "config": {
                        "code_source": "user",
                        "groups": ["department_name"],
                        "code": 'def compute(df):\n    return {"mean_score": df["score"].mean()}',
                    },
                },
            ],
            "edges": [_edge("src_emp", "n_agg"), _edge("src_emp", "n_sql"), _edge("src_emp", "n_py")],
        }
    )
    _, outputs = _run_graph(plan, {emp_id: small_emp})
    for nid in ("n_agg", "n_sql", "n_py"):
        assert outputs[nid, "output"].hidden is True
        assert outputs[nid, "output"].small_groups == 1
        assert all(v is None for row in _rows(outputs, nid) for v in row.values())

    # 涉人数据禁止 join 与 union
    pub_view = View(
        name="dataset",
        frame=pl.DataFrame(
            {
                "department_name": ["销售一部"],
                "score": [1.0],
                ROW_DEPARTMENT: ["dept_a"],
            }
        ),
        measures=frozenset({"score"}),
        dimensions=("department_name",),
        person_key=None,
        department_domain=DOMAIN,
        department_identity=ROW_DEPARTMENT,
        authorized_departments=SCOPE,
    )
    for kind, cfg, e_list in (
        (
            "join",
            {"left_key": "department_name", "right_key": "department_name", "how": "inner"},
            [_edge("src_emp", "comb", target_port="left"), _edge("src_pub", "comb", target_port="right")],
        ),
        (
            "union",
            {},
            [
                _edge("src_emp", "comb", target_port="main", ordinal=0),
                _edge("src_pub", "comb", target_port="main", ordinal=1),
            ],
        ),
    ):
        bad = Plan.model_validate(
            {
                "schema_version": 2,
                "nodes": [
                    {"type": "dataset", "id": "src_emp", "config_version": 1, "config": {"dataset_id": emp_id}},
                    {"type": "dataset", "id": "src_pub", "config_version": 1, "config": {"dataset_id": other_id}},
                    {"type": kind, "id": "comb", "config_version": 1, "config": cfg},
                ],
                "edges": e_list,
            }
        )
        g = PlanGraph(bad)
        g.validate({emp_id: small_emp, other_id: pub_view}, [], None, LIMITS)
        assert g.issues, f"涉人数据不应允许 {kind}"


def test_org_match_node_end_to_end_in_isolated_worker() -> None:
    """验证 org_match 节点在隔离进程内按经办工号左关联并保留原表行数。"""
    ds_id = uuid4()
    market = View(
        name="dataset",
        frame=pl.DataFrame(
            {
                "collect_id": ["R1", "R2"],
                "emp_no": ["001", "999"],
                "price": [10.0, 30.0],
                ROW_DEPARTMENT: ["scope:market", "scope:market"],
            }
        ),
        measures=frozenset({"price"}),
        dimensions=("collect_id", "emp_no"),
        person_key=None,
        department_domain=DOMAIN,
        department_identity=ROW_DEPARTMENT,
        authorized_departments=frozenset({"scope:market"}),
        scope_kind="business_scope",
        combine_allowed=True,
        cross_source_combine=True,
    )
    lookup = pl.DataFrame(
        {
            "_match_key": ["001"],
            "employee_no": ["001"],
            "employee_name": ["张敏"],
            "current_primary_department": ["华东市场部"],
        },
        schema={
            "_match_key": pl.String,
            "employee_no": pl.String,
            "employee_name": pl.String,
            "current_primary_department": pl.String,
        },
    )
    plan = Plan.model_validate(
        {
            "schema_version": 2,
            "nodes": [
                {"type": "dataset", "id": "src", "config_version": 1, "config": {"dataset_id": ds_id}},
                {
                    "type": "org_match",
                    "id": "n_org",
                    "config_version": 1,
                    "config": {
                        "mode": "employee_no",
                        "left_key": "emp_no",
                        "include_primary_department": True,
                    },
                },
            ],
            "edges": [_edge("src", "n_org")],
        }
    )
    _, outputs = _run_graph(plan, {ds_id: market}, org_lookups={"n_org": lookup})
    rows = _rows(outputs, "n_org")
    assert len(rows) == 2
    assert rows[0]["matched_employee_no"] == "001"
    assert rows[0]["matched_current_primary_department"] == "华东市场部"
    assert rows[1]["matched_employee_no"] is None


def test_phase2_nodes_clean_standardize_window_stats_and_subflow_end_to_end() -> None:
    """验证 clean / standardize / window_stats / subflow 四个二期新增节点在隔离进程端到端通过。"""
    ds_id = uuid4()
    rule_set_id = uuid4()
    subflow_id = uuid4()
    market = View(
        name="dataset",
        frame=pl.DataFrame(
            {
                "brand_raw": ["  茅台-A ", "飞天茅台", "五粮液 ", "泸州老窖"],
                "sales": [100.0, 200.0, 150.0, 50.0],
                ROW_DEPARTMENT: ["scope:m"] * 4,
            }
        ),
        measures=frozenset({"sales"}),
        dimensions=("brand_raw",),
        person_key=None,
        department_domain=DOMAIN,
        department_identity=ROW_DEPARTMENT,
        authorized_departments=frozenset({"scope:m"}),
        scope_kind="business_scope",
        combine_allowed=True,
        cross_source_combine=True,
    )
    plan = Plan.model_validate(
        {
            "schema_version": 2,
            "nodes": [
                {"type": "dataset", "id": "src", "config_version": 1, "config": {"dataset_id": ds_id}},
                {
                    "type": "clean",
                    "id": "n_clean",
                    "config_version": 1,
                    "config": {
                        "action": "regex_replace",
                        "column": "brand_raw",
                        "pattern": r"-[A-Z]+",
                        "replacement": "",
                    },
                },
                {
                    "type": "standardize",
                    "id": "n_std",
                    "config_version": 1,
                    "config": {
                        "column": "brand_raw",
                        "rule_set_id": str(rule_set_id),
                        "rule_version": 1,
                        "rule_set_name": "白酒品牌口径",
                        "rules": [
                            {"kind": "normalize", "operations": ["strip"]},
                            {"kind": "exact_map", "mapping": {"茅台": "贵州茅台", "飞天茅台": "贵州茅台"}},
                        ],
                        "output_column": "brand",
                    },
                },
                {
                    "type": "window_stats",
                    "id": "n_win",
                    "config_version": 1,
                    "config": {"metric": "market_share", "value_column": "sales"},
                },
                {
                    "type": "subflow",
                    "id": "n_sub",
                    "config_version": 1,
                    "config": {
                        "subflow_id": str(subflow_id),
                        "subflow_version": 1,
                        "subflow_name": "品牌汇总子流程",
                        "steps": [
                            {
                                "id": "s_agg",
                                "type": "aggregate",
                                "config_version": 1,
                                "config": {
                                    "groups": ["brand"],
                                    "measures": [{"op": "sum", "column": "sales", "alias": "total_sales"}],
                                },
                            },
                            {
                                "id": "s_sort",
                                "type": "sort",
                                "config_version": 1,
                                "config": {"column": "total_sales", "descending": True},
                            },
                        ],
                    },
                },
            ],
            "edges": [
                _edge("src", "n_clean"),
                _edge("n_clean", "n_std"),
                _edge("n_std", "n_win"),
                _edge("n_win", "n_sub"),
            ],
        }
    )
    _, outputs = _run_graph(plan, {ds_id: market})
    win_rows = _rows(outputs, "n_win")
    assert [r["brand"] for r in win_rows] == ["贵州茅台", "贵州茅台", "五粮液", "泸州老窖"]
    assert sum(float(str(r["sales_market_share"])) for r in win_rows) == pytest.approx(1.0)
    sub_rows = _rows(outputs, "n_sub")
    assert sub_rows == [
        {"brand": "贵州茅台", "total_sales": 300.0},
        {"brand": "五粮液", "total_sales": 150.0},
        {"brand": "泸州老窖", "total_sales": 50.0},
    ]


def test_phase3_ml_nodes_end_to_end_isolated() -> None:
    """验证 ml_cluster / ml_supervised / anomaly_detect / ts_forecast / association_rules 在隔离进程端到端通过。"""
    ds_ml = uuid4()
    ds_tx = uuid4()
    ml_view = View(
        name="dataset",
        frame=pl.DataFrame(
            {
                "period": [f"2026-{m:02d}" for m in range(1, 13)],
                "x1": [1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 10.0, 11.0, 12.0, 13.0, 14.0, 15.0],
                "x2": [2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 20.0, 21.0, 22.0, 23.0, 24.0, 25.0],
                "sales": [10.0, 20.0, 30.0, 40.0, 50.0, 60.0, 70.0, 80.0, 90.0, 100.0, 110.0, 500.0],
                ROW_DEPARTMENT: ["scope:m"] * 12,
            }
        ),
        measures=frozenset({"x1", "x2", "sales"}),
        dimensions=("period",),
        person_key=None,
        department_domain=DOMAIN,
        department_identity=ROW_DEPARTMENT,
        authorized_departments=frozenset({"scope:m"}),
        scope_kind="business_scope",
        combine_allowed=True,
        cross_source_combine=True,
    )
    tx_view = View(
        name="dataset",
        frame=pl.DataFrame(
            {
                "order_id": ["o1", "o1", "o2", "o2", "o3", "o3", "o4", "o4", "o5"],
                "sku": ["啤酒", "纸尿裤", "啤酒", "纸尿裤", "啤酒", "纸尿裤", "牛奶", "面包", "可乐"],
                ROW_DEPARTMENT: ["scope:m"] * 9,
            }
        ),
        measures=frozenset(),
        dimensions=("order_id", "sku"),
        person_key=None,
        department_domain=DOMAIN,
        department_identity=ROW_DEPARTMENT,
        authorized_departments=frozenset({"scope:m"}),
        scope_kind="business_scope",
        combine_allowed=True,
        cross_source_combine=True,
    )
    plan = Plan.model_validate(
        {
            "schema_version": 2,
            "nodes": [
                {"type": "dataset", "id": "src_ml", "config_version": 1, "config": {"dataset_id": ds_ml}},
                {"type": "dataset", "id": "src_tx", "config_version": 1, "config": {"dataset_id": ds_tx}},
                {
                    "type": "ml_cluster",
                    "id": "n_cluster",
                    "config_version": 1,
                    "config": {"feature_columns": ["x1", "x2"], "k": 2, "seed": 42},
                },
                {
                    "type": "ml_supervised",
                    "id": "n_reg",
                    "config_version": 1,
                    "config": {
                        "task_kind": "regression",
                        "feature_columns": ["x1", "x2"],
                        "target_column": "sales",
                        "seed": 42,
                    },
                },
                {
                    "type": "anomaly_detect",
                    "id": "n_anom",
                    "config_version": 1,
                    "config": {"value_column": "sales", "method": "mad_z", "threshold": 3.0},
                },
                {
                    "type": "ts_forecast",
                    "id": "n_fc",
                    "config_version": 1,
                    "config": {
                        "time_column": "period",
                        "value_column": "sales",
                        "method": "holt_linear",
                        "horizon": 2,
                    },
                },
                {
                    "type": "association_rules",
                    "id": "n_assoc",
                    "config_version": 1,
                    "config": {
                        "transaction_column": "order_id",
                        "item_column": "sku",
                        "min_support": 0.4,
                        "min_confidence": 0.8,
                        "min_lift": 1.0,
                    },
                },
            ],
            "edges": [
                _edge("src_ml", "n_cluster"),
                _edge("src_ml", "n_reg"),
                _edge("src_ml", "n_anom"),
                _edge("src_ml", "n_fc"),
                _edge("src_tx", "n_assoc"),
            ],
        }
    )
    _, outputs = _run_graph(plan, {ds_ml: ml_view, ds_tx: tx_view})
    for nid in ("n_cluster", "n_reg", "n_anom", "n_fc", "n_assoc"):
        st = outputs[nid, "output"]
        assert st.evaluation is not None
        assert st.evaluation.get("limitation_notice")
        assert st.notes
    anom_rows = _rows(outputs, "n_anom")
    assert any(r["is_anomaly"] is True for r in anom_rows)
    fc_rows = _rows(outputs, "n_fc")
    assert sum(1 for r in fc_rows if r["record_kind"] == "forecast") == 2
    assoc_rows = _rows(outputs, "n_assoc")
    assert any(r["antecedent"] == "啤酒" and r["consequent"] == "纸尿裤" for r in assoc_rows)


def test_batch7_cleaning_and_advanced_stats_nodes_end_to_end() -> None:
    """端到端覆盖第 7 批新增 7 类算子（空行列清理、多列拆分合并、留存队列、假设检验、ANOVA、抽样加权、问卷交叉）。"""
    ds_clean = uuid4()
    clean_frame = pl.DataFrame(
        {
            "code": ["A-10", "B-20", "   ", None],
            "empty_col": [None, None, None, None],
            "amount": [10.0, 20.0, None, None],
            ROW_DEPARTMENT: ["scope:c"] * 4,
        }
    )
    clean_view = View(
        "clean_src",
        clean_frame,
        measures=frozenset({"amount"}),
        dimensions=("code", "empty_col"),
        person_key=None,
        department_domain=DOMAIN,
        department_identity=ROW_DEPARTMENT,
        authorized_departments=frozenset({"scope:c"}),
        scope_kind="business_scope",
        combine_allowed=True,
        cross_source_combine=True,
    )

    ds_stats = uuid4()
    stats_frame = pl.DataFrame(
        {
            "entity": ["u1", "u1", "u2", "u3", "u3", "u4", "u5", "u6"],
            "event_date": [
                date(2026, 1, 5),
                date(2026, 2, 8),
                date(2026, 1, 12),
                date(2026, 2, 3),
                date(2026, 3, 9),
                date(2026, 1, 15),
                date(2026, 2, 18),
                date(2026, 3, 20),
            ],
            "grp": ["A", "A", "A", "B", "B", "B", "C", "C"],
            "channel": ["线上", "线上,门店", "门店", "线上", "门店", "线上,门店", "门店", "线上"],
            "val": [10.0, 12.0, 14.0, 20.0, 22.0, 24.0, 30.0, 32.0],
            "weight": [1.0, 2.0, 1.0, 1.5, 1.5, 2.0, 1.0, 1.0],
            ROW_DEPARTMENT: ["scope:s"] * 8,
        }
    )
    stats_view = View(
        "stats_src",
        stats_frame,
        measures=frozenset({"val", "weight"}),
        dimensions=("entity", "event_date", "grp", "channel"),
        person_key=None,
        department_domain=DOMAIN,
        department_identity=ROW_DEPARTMENT,
        authorized_departments=frozenset({"scope:s"}),
        scope_kind="business_scope",
        combine_allowed=True,
        cross_source_combine=True,
    )

    plan = Plan.model_validate(
        {
            "schema_version": 2,
            "nodes": [
                {"type": "dataset", "id": "src_c", "config_version": 1, "config": {"dataset_id": ds_clean}},
                {"type": "dataset", "id": "src_s", "config_version": 1, "config": {"dataset_id": ds_stats}},
                {
                    "type": "drop_empty",
                    "id": "n_drop",
                    "config_version": 1,
                    "config": {"scope": "both", "treat_whitespace_as_empty": True, "column_null_threshold": 1.0},
                },
                {
                    "type": "split_merge_columns",
                    "id": "n_split",
                    "config_version": 1,
                    "config": {
                        "mode": "split",
                        "source_column": "code",
                        "split_by": "delimiter",
                        "delimiter": "-",
                        "split_count": 2,
                        "output_names": "prefix,suffix",
                    },
                },
                {
                    "type": "cohort_retention",
                    "id": "n_cohort",
                    "config_version": 1,
                    "config": {
                        "entity_column": "entity",
                        "period_column": "event_date",
                        "granularity": "month",
                        "max_periods": 3,
                    },
                },
                {
                    "type": "hypothesis_test",
                    "id": "n_hyp",
                    "config_version": 1,
                    "config": {
                        "test_kind": "welch_t",
                        "group_column": "grp",
                        "value_column": "val",
                        "group_a": "A",
                        "group_b": "B",
                    },
                },
                {
                    "type": "anova_test",
                    "id": "n_anova",
                    "config_version": 1,
                    "config": {"group_column": "grp", "value_column": "val"},
                },
                {
                    "type": "weighted_stats",
                    "id": "n_weighted",
                    "config_version": 1,
                    "config": {"value_column": "val", "weight_column": "weight", "group_by": ["grp"]},
                },
                {
                    "type": "crosstab_analysis",
                    "id": "n_crosstab",
                    "config_version": 1,
                    "config": {"row_column": "grp", "col_column": "channel", "multi_select_delimiter": ","},
                },
            ],
            "edges": [
                _edge("src_c", "n_drop"),
                _edge("n_drop", "n_split"),
                _edge("src_s", "n_cohort"),
                _edge("src_s", "n_hyp"),
                _edge("src_s", "n_anova"),
                _edge("src_s", "n_weighted"),
                _edge("src_s", "n_crosstab"),
            ],
        }
    )
    _, outputs = _run_graph(plan, {ds_clean: clean_view, ds_stats: stats_view})
    drop_rows = _rows(outputs, "n_drop")
    assert len(drop_rows) == 2
    assert "empty_col" not in drop_rows[0]
    split_rows = _rows(outputs, "n_split")
    assert [(r["prefix"], r["suffix"]) for r in split_rows] == [("A", "10"), ("B", "20")]
    for nid in ("n_cohort", "n_hyp", "n_anova", "n_weighted", "n_crosstab"):
        assert outputs[nid, "output"].notes
        assert outputs[nid, "output"].evaluation is not None
    assert _rows(outputs, "n_hyp")[0]["p_value"] is not None
    assert _rows(outputs, "n_anova")[0]["f_statistic"] is not None
    assert len(_rows(outputs, "n_weighted")) == 3
    assert len(_rows(outputs, "n_crosstab")) > 0
