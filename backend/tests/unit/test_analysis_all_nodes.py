"""全节点端到端验证测试：覆盖目录中注册的全部 21 种分析节点。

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
from app.engine.analytics.nodes import ExcelNode, Scalar, registry
from app.engine.analytics.plan import Parameter, Plan, State
from app.engine.analytics.sandbox import DEPARTMENT_MATCH, ROW_DEPARTMENT, Limits, View
from app.modules.analysis.excel import Binding, Departments, consume, preview
from app.modules.analysis.schemas import Classification, ExcelInspection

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
        "aggregate",
        "post_calc",
        "select_rename",
        "sort",
        "trim",
        "convert_type",
        "missing_values",
        "validate_unique",
        "deduplicate",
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
) -> tuple[PlanGraph, dict[Address, State]]:
    graph = PlanGraph(plan, target=target)
    graph.validate(views, params or [], values, LIMITS)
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
    )
    outputs = run_isolated(Job(LIMITS), graph, views, execution.scope, port, lambda *_: None)
    return graph, outputs


def _rows(outputs: dict[Address, State], node_id: str, port: str = "output") -> list[dict[str, object]]:
    return outputs[node_id, port].visible(False).to_dicts()


def _build_excel_view(template_id: UUID, node_id: str) -> View:
    """用真实 Excel/WPS ZIP 目录项构建工作簿，走完 parse -> preview -> consume 全链路。"""
    book = Workbook()
    sheet = book.worksheets[0]
    sheet.title = "台账"
    # 包含尾部空列、文本首尾空白、日期字符串、待去重行和可填零数值
    sheet.append(["部门名称", "project", "region", "biz_date", "amount", "bonus", None])
    sheet.append(["销售一部", "  项目A ", "华东", "2026-01-15", 100, 10, None])
    sheet.append(["销售一部", "项目A", "华东", "2026-01-15", 250, 20, None])  # 同键较高值，去重后应保留
    sheet.append(["销售一部", " 项目B  ", "华东", "2026-02-20", 150, None, None])
    sheet.append(["销售二部", "项目C", "华南", "2026-03-10", 300, 30, None])
    sheet.append(["销售二部", "项目D", "华南", "2026-03-18", 80, 5, None])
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
    assert layout.headers == ["部门名称", "project", "region", "biz_date", "amount", "bonus"]

    ctx = Mock(spec=TenantContext, tenant_id=uuid4(), employee_id=uuid4(), session_id=uuid4(), session_version=1)
    ctx.require_human_account_id.return_value = uuid4()
    binding = Binding(uuid4(), node_id, template_id, 1)
    fields: dict[str, Classification] = {
        "project": "dimension",
        "region": "dimension",
        "biz_date": "dimension",
        "amount": "measure",
        "bonus": "measure",
    }
    allowed = Departments(
        pl.DataFrame(
            [("dept_a", "销售一部", "总部/销售一部"), ("dept_b", "销售二部", "总部/销售二部")],
            schema=["uuid", "name", "path"],
            orient="row",
        )
    )
    box = SecretBox(generate_encryption_key())
    now = datetime.now(UTC)
    payload = ExcelInspection(
        run_id=binding.run,
        node_id=node_id,
        dataset_id=template_id,
        version=1,
        xlsx="unused",
        sheet="台账",
        department=1,
        department_mode="name",
        mapping={"project": 2, "region": 3, "biz_date": 4, "amount": 5, "bonus": 6},
    )
    checked = preview(ctx, payload, fields, layout, raw_frame, allowed, box, lambda: now)
    assert checked.ticket
    assert checked.count == 5
    consumed = consume(ctx, binding, checked.ticket, fields, allowed, LIMITS, box, lambda: now)
    return View(
        name="dataset",
        frame=consumed,
        measures=frozenset({"amount", "bonus"}),
        dimensions=("project", "region", "biz_date"),
        person_key=None,
        department_domain=DOMAIN,
        department_identity=ROW_DEPARTMENT,
        authorized_departments=SCOPE,
    )


def test_registry_coverage_is_complete() -> None:
    registered = {spec.type for spec in registry.specs(manage=True, author=True)}
    assert registered == COVERED_NODE_TYPES, (
        f"全节点验证集合与注册表不一致：缺少 {registered - COVERED_NODE_TYPES}，多余 {COVERED_NODE_TYPES - registered}"
    )


def test_non_personal_pipeline_covers_excel_processing_combine_calc_code_and_display() -> None:
    """单张真实 DAG 端到端验证全部 20 种非涉人可用节点。"""
    template_id = uuid4()
    budget_id = uuid4()
    excel_node = ExcelNode(type="excel", id="src_excel", config_version=1, config={"dataset_id": template_id})
    excel_view = _build_excel_view(template_id, "src_excel")

    budget_view = View(
        name="dataset",
        frame=pl.DataFrame(
            {
                "project": ["项目A", "项目B", "项目C", "项目D"],
                "budget": [500.0, 200.0, 400.0, 100.0],
                ROW_DEPARTMENT: ["dept_a", "dept_a", "dept_b", "dept_b"],
            }
        ),
        measures=frozenset({"budget"}),
        dimensions=("project",),
        person_key=None,
        department_domain=DOMAIN,
        department_identity=ROW_DEPARTMENT,
        authorized_departments=SCOPE,
    )

    nodes: list[dict[str, object]] = [
        # 1. excel & 2. dataset
        excel_node.model_dump(mode="python"),
        {"type": "dataset", "id": "src_budget", "config_version": 1, "config": {"dataset_id": budget_id}},
        # 3. trim
        {"type": "trim", "id": "n_trim", "config_version": 1, "config": {"column": "project", "side": "both"}},
        # 4. convert_type
        {
            "type": "convert_type",
            "id": "n_convert",
            "config_version": 1,
            "config": {"column": "biz_date", "target": "date", "date_format": "iso"},
        },
        # 5. missing_values
        {
            "type": "missing_values",
            "id": "n_missing",
            "config_version": 1,
            "config": {"column": "bonus", "action": "zero"},
        },
        # 6. deduplicate
        {
            "type": "deduplicate",
            "id": "n_dedup",
            "config_version": 1,
            "config": {"keys": ["project"], "order_by": "amount", "descending": True},
        },
        # 7. validate_unique
        {
            "type": "validate_unique",
            "id": "n_unique",
            "config_version": 1,
            "config": {"keys": ["project"]},
        },
        # 8. filter (数值字面量筛选：保留 amount >= 100，去掉 项目D=80)
        {
            "type": "filter",
            "id": "n_filter",
            "config_version": 1,
            "config": {"column": "amount", "op": "ge", "value": 100},
        },
        # 9. split (按 amount >= 200 分流到 matched / unmatched)
        {
            "type": "split",
            "id": "n_split",
            "config_version": 1,
            "config": {"column": "amount", "op": "ge", "value": 200},
        },
        # 10. union (把 matched 与 unmatched 严格追加回全量)
        {"type": "union", "id": "n_union", "config_version": 1, "config": {}},
        # 11. join (同部门关联预算表)
        {
            "type": "join",
            "id": "n_join",
            "config_version": 1,
            "config": {"left_key": "project", "right_key": "project", "how": "inner"},
        },
        # 12. formula (计算实付总额)
        {
            "type": "formula",
            "id": "n_formula",
            "config_version": 1,
            "config": {"alias": "net_amount", "expression": "amount + bonus"},
        },
        # 13. aggregate (按区域汇总)
        {
            "type": "aggregate",
            "id": "n_agg",
            "config_version": 1,
            "config": {
                "groups": ["region"],
                "measures": [
                    {"op": "sum", "column": "net_amount", "alias": "total_net"},
                    {"op": "sum", "column": "budget", "alias": "total_budget"},
                    {"op": "count", "column": None, "alias": "item_count"},
                    {"op": "avg", "column": "amount", "alias": "avg_amount"},
                ],
                "display": "table",
            },
        },
        # 14. post_calc (计算执行比值)
        {
            "type": "post_calc",
            "id": "n_ratio",
            "config_version": 1,
            "config": {"numerator": "total_net", "denominator": "total_budget", "alias": "exec_ratio"},
        },
        # 15. select_rename (选列与改名)
        {
            "type": "select_rename",
            "id": "n_select",
            "config_version": 1,
            "config": {
                "columns": {
                    "region": "area",
                    "total_net": "net_sum",
                    "exec_ratio": "ratio",
                    "item_count": "cnt",
                }
            },
        },
        # 16. sort (按 net_sum 降序)
        {
            "type": "sort",
            "id": "n_sort",
            "config_version": 1,
            "config": {"column": "net_sum", "descending": True},
        },
        # 17. output (表格 / 透视表 / 图表展示)
        {"type": "output", "id": "n_output_table", "config_version": 1, "config": {"display": "table"}},
        {"type": "output", "id": "n_output_pivot", "config_version": 1, "config": {"display": "pivot"}},
        {"type": "output", "id": "n_output_chart", "config_version": 1, "config": {"display": "chart"}},
        # 18. chart (柱状图 / 折线图 / 饼图 / 表格四种模式)
        {
            "type": "chart",
            "id": "n_chart_bar",
            "config_version": 1,
            "config": {"chart_type": "bar", "axis": "area", "measures": ["net_sum", "ratio"]},
        },
        {
            "type": "chart",
            "id": "n_chart_pie",
            "config_version": 1,
            "config": {"chart_type": "pie", "axis": "area", "measures": ["net_sum"]},
        },
        {
            "type": "chart",
            "id": "n_chart_table",
            "config_version": 1,
            "config": {"chart_type": "table", "axis": "area", "measures": ["net_sum", "ratio"]},
        },
        # 19. sql (受限聚合 SQL)
        {
            "type": "sql",
            "id": "n_sql",
            "config_version": 1,
            "config": {
                "code_source": "user",
                "sql": "SELECT region, sum(amount), count(*) FROM dataset GROUP BY region",
            },
        },
        # 20. python (非涉人逐行计算)
        {
            "type": "python",
            "id": "n_python",
            "config_version": 1,
            "config": {
                "code_source": "user",
                "code": 'def compute(df):\n    return df.with_columns((pl.col("amount") * 2).alias("double_amount"))',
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
    views = {excel_node.source_id: excel_view, budget_id: budget_view}
    _, cache = _run_graph(plan, views)

    # 校验每个关键节点输出
    # deduplicate 后：项目A保留250、项目B=150(bonus填零0.0)、项目C=300、项目D=80，共4行
    dedup_rows = {r["project"]: r for r in _rows(cache, "n_dedup")}
    assert len(dedup_rows) == 4
    assert dedup_rows["项目A"]["amount"] == 250.0
    assert dedup_rows["项目B"]["bonus"] == 0.0
    assert dedup_rows["项目A"]["biz_date"] == date(2026, 1, 15)

    # filter (amount >= 100)：过滤掉 项目D(80)，剩3行
    assert len(_rows(cache, "n_filter")) == 3

    # split (amount >= 200)：matched={项目A(250), 项目C(300)}, unmatched={项目B(150)}
    matched_projects = {r["project"] for r in _rows(cache, "n_split", "matched")}
    unmatched_projects = {r["project"] for r in _rows(cache, "n_split", "unmatched")}
    assert matched_projects == {"项目A", "项目C"}
    assert unmatched_projects == {"项目B"}

    # union：合并回3行，且 matched 在前、unmatched 在后
    union_rows = _rows(cache, "n_union")
    assert len(union_rows) == 3
    assert union_rows[-1]["project"] == "项目B"

    # formula：net_amount = amount + bonus -> 项目A=270, 项目B=150, 项目C=330
    formula_by_project = {r["project"]: r for r in _rows(cache, "n_formula")}
    assert formula_by_project["项目A"]["net_amount"] == 270.0
    assert formula_by_project["项目B"]["net_amount"] == 150.0
    assert formula_by_project["项目C"]["net_amount"] == 330.0

    # sort -> output / chart：华东 total_net=420 (budget=700, ratio=0.6), 华南 total_net=330 (budget=400, ratio=0.825)
    sorted_rows = _rows(cache, "n_sort")
    assert [r["area"] for r in sorted_rows] == ["华东", "华南"]
    assert sorted_rows[0]["net_sum"] == pytest.approx(420.0)
    assert sorted_rows[0]["ratio"] == pytest.approx(420.0 / 700.0)
    assert sorted_rows[0]["cnt"] == 2
    assert sorted_rows[1]["net_sum"] == pytest.approx(330.0)
    assert sorted_rows[1]["ratio"] == pytest.approx(330.0 / 400.0)

    # output 和 chart 透传最终汇总结果
    assert _rows(cache, "n_output_table") == sorted_rows
    assert _rows(cache, "n_output_pivot") == sorted_rows
    assert _rows(cache, "n_output_chart") == sorted_rows
    assert _rows(cache, "n_chart_bar") == sorted_rows
    assert _rows(cache, "n_chart_pie") == sorted_rows
    assert _rows(cache, "n_chart_table") == sorted_rows

    # sql 节点校验：华东 sum=400 count=2, 华南 sum=300 count=1
    sql_rows = {r["region"]: r for r in _rows(cache, "n_sql")}
    assert len(sql_rows) == 2
    assert list(sql_rows["华东"].values())[1:] == [400.0, 2]
    assert list(sql_rows["华南"].values())[1:] == [300.0, 1]

    # python 节点校验：新增 double_amount = amount * 2
    py_by_project = {r["project"]: r["double_amount"] for r in _rows(cache, "n_python")}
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
