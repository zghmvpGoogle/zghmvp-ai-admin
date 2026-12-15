"""P1-06 (#313) 授权跨来源组合与 Q56 可选经办员工/部门匹配单元行为与反例测试。"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any
from uuid import UUID, uuid4

import polars as pl
import pytest
from pydantic import ValidationError

from app.core.errors import AppError, ErrorCode
from app.engine.analytics.execution import Execution
from app.engine.analytics.graph import PlanGraph
from app.engine.analytics.isolated_plan import run as run_isolated
from app.engine.analytics.isolation import Job
from app.engine.analytics.nodes import (
    LOCAL_EXCEL_DEPARTMENT,
    LOCAL_EXCEL_DOMAIN,
    ExcelNode,
    OrgMatchConfig,
    OrgMatchNode,
)
from app.engine.analytics.org_match import OrgMatchError, apply_org_match, empty_org_lookup
from app.engine.analytics.plan import Plan, State
from app.engine.analytics.sandbox import ROW_DEPARTMENT, Limits, View
from app.modules.analysis.market_baseline import GoldenExpectation, golden_edge_case_tables, golden_market_batches
from app.modules.analysis.schemas import Run
from app.modules.analysis.validation import evaluate
from tests.unit.test_analysis_plan import LIMITS, source

TENANT_A = uuid4()
TENANT_B = uuid4()


def _business_view(
    frame: pl.DataFrame,
    *,
    dataset_id: UUID | None = None,
    tenant: UUID = TENANT_A,
    combine_allowed: bool = True,
    restricted: bool = False,
    dimensions: tuple[str, ...] | None = None,
    measures: frozenset[str] | None = None,
) -> View:
    dims = (
        dimensions
        if dimensions is not None
        else tuple(col for col, dtype in frame.schema.items() if not dtype.is_numeric())
    )
    meas = (
        measures
        if measures is not None
        else frozenset(col for col, dtype in frame.schema.items() if dtype.is_numeric())
    )
    tag = f"scope:{dataset_id or uuid4()}"
    tagged = frame.with_columns(pl.lit(tag, dtype=pl.String).alias(ROW_DEPARTMENT))
    return View(
        name="dataset",
        frame=tagged,
        measures=meas,
        dimensions=dims,
        person_key=None,
        department_domain=tenant,
        department_identity=ROW_DEPARTMENT,
        authorized_departments=frozenset({tag}),
        scope_kind="business_scope",
        combine_allowed=combine_allowed,
        cross_source_combine=combine_allowed,
        restricted=restricted,
    )


def _excel_view(frame: pl.DataFrame) -> View:
    dims = tuple(col for col, dtype in frame.schema.items() if not dtype.is_numeric())
    meas = frozenset(col for col, dtype in frame.schema.items() if dtype.is_numeric())
    tagged = frame.with_columns(pl.lit(LOCAL_EXCEL_DEPARTMENT, dtype=pl.String).alias(ROW_DEPARTMENT))
    return View(
        name="dataset",
        frame=tagged,
        measures=meas,
        dimensions=dims,
        person_key=None,
        department_domain=LOCAL_EXCEL_DOMAIN,
        department_identity=ROW_DEPARTMENT,
        authorized_departments=frozenset({LOCAL_EXCEL_DEPARTMENT}),
        scope_kind="local_excel",
        combine_allowed=True,
        cross_source_combine=True,
        restricted=False,
    )


def _edge(
    source_id: str,
    target_id: str,
    *,
    source_port: str = "output",
    target_port: str = "main",
    ordinal: int = 0,
) -> dict[str, object]:
    return {
        "id": f"e_{source_id}_{source_port}_{target_id}_{target_port}_{ordinal}",
        "source": source_id,
        "source_port": source_port,
        "target": target_id,
        "target_port": target_port,
        "ordinal": ordinal,
    }


def _exec(
    plan: Plan,
    views: dict[UUID, View],
    *,
    org_lookups: dict[str, pl.DataFrame] | None = None,
    limits: Limits = LIMITS,
) -> dict[str, list[dict[str, Any]]]:
    graph = PlanGraph(plan)
    execution = Execution(
        tenant=TENANT_A,
        account=uuid4(),
        employee=uuid4(),
        policy=1,
        config=(1, 1),
        dataset_versions=dict.fromkeys(views, 1),
        views=views,
        values={},
        threshold=limits.threshold,
        mode="run",
        org_lookups=org_lookups,
    )
    result = asyncio.run(
        evaluate(
            graph,
            [],
            Run(version=1),
            views,
            limits,
            False,
            [],
            execution=execution,
            org_lookups=org_lookups,
        )
    )
    return {node.node_id: list(node.rows) for node in result.nodes}


def test_cross_source_union_reversed_columns_and_golden_dual_branch_without_org_match() -> None:
    """#307 金标准无经办匹配分支：持久文件(A批) + 无部门外表(B批，列顺序颠倒) 追加去重后双分支均价精确达标。"""
    exp = GoldenExpectation()
    batch_a, batch_b_orig = golden_market_batches(include_collector=False)
    batch_b = batch_b_orig.select(list(reversed(batch_b_orig.columns)))

    ds_a, ds_b = uuid4(), uuid4()
    views = {
        ds_a: _business_view(batch_a, dataset_id=ds_a, combine_allowed=True),
        ds_b: _business_view(batch_b, dataset_id=ds_b, combine_allowed=True),
    }
    plan = Plan.model_validate(
        {
            "schema_version": 2,
            "nodes": [
                {"id": "src_a", "type": "dataset", "config_version": 1, "config": {"dataset_id": ds_a}},
                {"id": "src_b", "type": "dataset", "config_version": 1, "config": {"dataset_id": ds_b}},
                {"id": "u", "type": "union", "config_version": 1, "config": {}},
                {
                    "id": "dedup",
                    "type": "deduplicate",
                    "config_version": 1,
                    "config": {"keys": ["collect_id"], "order_by": "batch", "descending": False},
                },
                {
                    "id": "agg_record",
                    "type": "aggregate",
                    "config_version": 1,
                    "config": {
                        "groups": [],
                        "measures": [
                            {"op": "count", "column": None, "alias": "row_cnt"},
                            {"op": "sum", "column": "price", "alias": "total_price"},
                            {"op": "avg", "column": "price", "alias": "record_avg"},
                        ],
                    },
                },
                {
                    "id": "agg_store",
                    "type": "aggregate",
                    "config_version": 1,
                    "config": {
                        "groups": ["store"],
                        "measures": [{"op": "avg", "column": "price", "alias": "store_avg"}],
                    },
                },
                {
                    "id": "agg_eq",
                    "type": "aggregate",
                    "config_version": 1,
                    "config": {
                        "groups": [],
                        "measures": [{"op": "avg", "column": "store_avg", "alias": "equal_weight_avg"}],
                    },
                },
            ],
            "edges": [
                _edge("src_a", "u", target_port="main", ordinal=0),
                _edge("src_b", "u", target_port="main", ordinal=1),
                _edge("u", "dedup"),
                _edge("dedup", "agg_record"),
                _edge("dedup", "agg_store"),
                _edge("agg_store", "agg_eq"),
            ],
        }
    )

    rows_by_node = _exec(plan, views)
    assert len(rows_by_node["dedup"]) == exp.deduplicated_rows
    assert rows_by_node["agg_record"] == [
        {
            "row_cnt": exp.deduplicated_rows,
            "total_price": pytest.approx(exp.total_price),
            "record_avg": pytest.approx(exp.record_avg_price),
        }
    ]
    store_rows = {r["store"]: r["store_avg"] for r in rows_by_node["agg_store"]}
    assert store_rows == dict(exp.store_avg_prices)
    assert rows_by_node["agg_eq"] == [{"equal_weight_avg": pytest.approx(exp.equal_weight_store_avg_price)}]


def test_cross_source_join_business_and_local_excel_and_rejects_duplicate_right_key() -> None:
    """无部门外表 + 临时 Excel 跨源按业务键左/内关联；右表重复键硬阻断，绝不倍增行数。"""
    batch_a, batch_b = golden_market_batches(include_collector=False)
    combined_df = pl.concat([batch_a, batch_b]).unique(subset=["collect_id"], keep="first", maintain_order=True)
    ds_market = uuid4()
    excel_node = ExcelNode(
        id="src_store_dim",
        type="excel",
        config_version=1,
        config={"columns": {"store": "dimension", "channel": "dimension"}},
    )
    unique_store_dim = pl.DataFrame({"store": ["甲", "乙"], "channel": ["商超", "便利店"]})
    dup_store_dim = golden_edge_case_tables()["duplicate_right_key_lookup"]

    plan = Plan.model_validate(
        {
            "schema_version": 2,
            "nodes": [
                {"id": "src_market", "type": "dataset", "config_version": 1, "config": {"dataset_id": ds_market}},
                excel_node.model_dump(mode="python"),
                {
                    "id": "j",
                    "type": "join",
                    "config_version": 1,
                    "config": {"left_key": "store", "right_key": "store", "how": "left"},
                },
            ],
            "edges": [
                _edge("src_market", "j", target_port="left"),
                _edge("src_store_dim", "j", target_port="right"),
            ],
        }
    )

    ok_views = {
        ds_market: _business_view(combined_df, dataset_id=ds_market, combine_allowed=True),
        excel_node.source_id: _excel_view(unique_store_dim),
    }
    rows = _exec(plan, ok_views)["j"]
    assert len(rows) == 3
    assert sum(float(r["price"]) for r in rows) == pytest.approx(60.0)
    assert {r["store"]: r["channel"] for r in rows} == {"甲": "商超", "乙": "便利店"}

    bad_views = {
        ds_market: _business_view(combined_df, dataset_id=ds_market, combine_allowed=True),
        excel_node.source_id: _excel_view(dup_store_dim),
    }
    with pytest.raises(AppError) as err:
        _exec(plan, bad_views)
    assert err.value.code is ErrorCode.VALIDATION_FAILED
    assert "duplicate_right_key" in str(err.value.detail)


def test_combine_forbidden_cannot_be_bypassed_by_rename_formula_or_split() -> None:
    """缺少 combine 权限的来源不得借选列改名、隐藏列、公式或条件分流绕过跨源组合限制。"""
    ds_restricted, ds_other = uuid4(), uuid4()
    left_df = pl.DataFrame({"store": ["甲", "乙"], "price": [10.0, 20.0], "secret_tag": ["s1", "s2"]})
    right_df = pl.DataFrame({"store": ["甲", "乙"], "channel": ["商超", "便利店"]})
    views = {
        ds_restricted: _business_view(left_df, dataset_id=ds_restricted, combine_allowed=False, restricted=True),
        ds_other: _business_view(right_df, dataset_id=ds_other, combine_allowed=True),
    }

    # 经过 select_rename（隐藏 secret_tag 并改名 store -> s）-> formula -> split -> join 仍必须 403 combine_forbidden
    plan = Plan.model_validate(
        {
            "schema_version": 2,
            "nodes": [
                {"id": "src_l", "type": "dataset", "config_version": 1, "config": {"dataset_id": ds_restricted}},
                {"id": "src_r", "type": "dataset", "config_version": 1, "config": {"dataset_id": ds_other}},
                {
                    "id": "sel",
                    "type": "select_rename",
                    "config_version": 1,
                    "config": {"columns": {"store": "s", "price": "p"}},
                },
                {
                    "id": "frm",
                    "type": "formula",
                    "config_version": 1,
                    "config": {"alias": "p2", "expression": "p * 2"},
                },
                {
                    "id": "sp",
                    "type": "split",
                    "config_version": 1,
                    "config": {"column": "p", "op": "gt", "value": 0},
                },
                {
                    "id": "j",
                    "type": "join",
                    "config_version": 1,
                    "config": {"left_key": "s", "right_key": "store", "how": "left"},
                },
            ],
            "edges": [
                _edge("src_l", "sel"),
                _edge("sel", "frm"),
                _edge("frm", "sp"),
                _edge("sp", "j", source_port="matched", target_port="left"),
                _edge("src_r", "j", target_port="right"),
            ],
        }
    )

    with pytest.raises(AppError) as err:
        _exec(plan, views)
    assert err.value.code is ErrorCode.PERMISSION_DENIED
    assert "combine_forbidden" in str(err.value.detail)

    # 验证单源内 split -> union 仍可正常执行（非跨源组合）
    single_source_plan = Plan.model_validate(
        {
            "schema_version": 2,
            "nodes": [
                {"id": "src_l", "type": "dataset", "config_version": 1, "config": {"dataset_id": ds_restricted}},
                {
                    "id": "sp",
                    "type": "split",
                    "config_version": 1,
                    "config": {"column": "price", "op": "ge", "value": 15},
                },
                {"id": "u", "type": "union", "config_version": 1, "config": {}},
            ],
            "edges": [
                _edge("src_l", "sp"),
                _edge("sp", "u", source_port="matched", target_port="main", ordinal=0),
                _edge("sp", "u", source_port="unmatched", target_port="main", ordinal=1),
            ],
        }
    )
    single_rows = _exec(single_source_plan, {ds_restricted: views[ds_restricted]})["u"]
    assert len(single_rows) == 2

    # 校验 PortState 逐端口单调传播 restricted 标记，严禁解除受限标记
    g = PlanGraph(single_source_plan)
    g.validate({ds_restricted: views[ds_restricted]}, [], None, LIMITS)
    assert g.states["u", "output"].restricted is True
    assert g.states["u", "output"].combine_allowed is False
    assert g.states["u", "output"].sources == frozenset({ds_restricted})


def test_cross_tenant_business_views_cannot_be_combined() -> None:
    """不同租户域的非涉人业务表即使均带 combine 标志也严禁跨租户组合。"""
    ds_a, ds_b = uuid4(), uuid4()
    df = pl.DataFrame({"store": ["甲"], "price": [10.0]})
    views = {
        ds_a: _business_view(df, dataset_id=ds_a, tenant=TENANT_A, combine_allowed=True),
        ds_b: _business_view(df, dataset_id=ds_b, tenant=TENANT_B, combine_allowed=True),
    }
    plan = Plan.model_validate(
        {
            "schema_version": 2,
            "nodes": [
                {"id": "a", "type": "dataset", "config_version": 1, "config": {"dataset_id": ds_a}},
                {"id": "b", "type": "dataset", "config_version": 1, "config": {"dataset_id": ds_b}},
                {"id": "u", "type": "union", "config_version": 1, "config": {}},
            ],
            "edges": [
                _edge("a", "u", target_port="main", ordinal=0),
                _edge("b", "u", target_port="main", ordinal=1),
            ],
        }
    )
    with pytest.raises(AppError) as err:
        _exec(plan, views)
    assert "missing_department" in str(err.value.detail)


def test_org_match_golden_employee_no_preserves_leading_zeros_and_unmatched_rows() -> None:
    """#307 有经办工号 '001' 匹配分支：保留前导零、保留乙未匹配行、总行数仍为 3 且合计 60。"""
    batch_a, batch_b = golden_market_batches(include_collector=True)
    # 模拟将乙记录经办工号标为 "未匹配"，与 04-实施与验收.md 样例完全一致
    batch_b = batch_b.with_columns(pl.col("collector_emp_no").fill_null("未匹配"))
    ds_a, ds_b = uuid4(), uuid4()
    views = {
        ds_a: _business_view(batch_a, dataset_id=ds_a, combine_allowed=True),
        ds_b: _business_view(batch_b, dataset_id=ds_b, combine_allowed=True),
    }
    emp_lookup = pl.DataFrame(
        {
            "_match_key": ["001"],
            "employee_no": ["001"],
            "employee_name": ["张敏"],
            "employee_status": ["active"],
            "current_primary_department": ["华东市场部"],
        },
        schema={
            "_match_key": pl.String,
            "employee_no": pl.String,
            "employee_name": pl.String,
            "employee_status": pl.String,
            "current_primary_department": pl.String,
        },
    )
    plan = Plan.model_validate(
        {
            "schema_version": 2,
            "nodes": [
                {"id": "a", "type": "dataset", "config_version": 1, "config": {"dataset_id": ds_a}},
                {"id": "b", "type": "dataset", "config_version": 1, "config": {"dataset_id": ds_b}},
                {"id": "u", "type": "union", "config_version": 1, "config": {}},
                {
                    "id": "dedup",
                    "type": "deduplicate",
                    "config_version": 1,
                    "config": {"keys": ["collect_id"], "order_by": "batch", "descending": False},
                },
                {
                    "id": "match_emp",
                    "type": "org_match",
                    "config_version": 1,
                    "config": {
                        "mode": "employee_no",
                        "left_key": "collector_emp_no",
                        "include_primary_department": True,
                        "include_status": True,
                        "on_conflict": "reject",
                        "output_prefix": "matched",
                    },
                },
                {
                    "id": "agg_total",
                    "type": "aggregate",
                    "config_version": 1,
                    "config": {
                        "groups": [],
                        "measures": [
                            {"op": "count", "column": None, "alias": "cnt"},
                            {"op": "sum", "column": "price", "alias": "total_price"},
                            {"op": "avg", "column": "price", "alias": "record_avg"},
                        ],
                    },
                },
            ],
            "edges": [
                _edge("a", "u", target_port="main", ordinal=0),
                _edge("b", "u", target_port="main", ordinal=1),
                _edge("u", "dedup"),
                _edge("dedup", "match_emp"),
                _edge("match_emp", "agg_total"),
            ],
        }
    )

    out = _exec(plan, views, org_lookups={"match_emp": emp_lookup})
    matched_rows = out["match_emp"]
    assert len(matched_rows) == 3
    assert out["agg_total"] == [{"cnt": 3, "total_price": pytest.approx(60.0), "record_avg": pytest.approx(20.0)}]
    by_id = {r["collect_id"]: r for r in matched_rows}
    assert by_id["R1"]["matched_employee_no"] == "001"
    assert by_id["R1"]["matched_employee_name"] == "张敏"
    assert by_id["R1"]["matched_employee_status"] == "active"
    assert by_id["R1"]["matched_current_primary_department"] == "华东市场部"
    assert by_id["R2"]["matched_employee_no"] == "001"
    # 乙门店未匹配记录完整保留，匹配列全为 None
    assert by_id["R3"]["store"] == "乙"
    assert by_id["R3"]["price"] == pytest.approx(30.0)
    assert by_id["R3"]["matched_employee_no"] is None
    assert by_id["R3"]["matched_employee_name"] is None
    assert by_id["R3"]["matched_current_primary_department"] is None


def test_org_match_rejects_display_name_guessing_and_numeric_left_key() -> None:
    """反例：schema 直接拒绝按姓名猜测模式，且禁止将数值列直接作工号匹配（防前导零丢失）。"""
    with pytest.raises(ValidationError):
        OrgMatchConfig.model_validate({"mode": "display_name", "left_key": "handler_name"})
    with pytest.raises(ValidationError):
        OrgMatchConfig.model_validate({"mode": "employee_name", "left_key": "handler_name"})
    with pytest.raises(ValidationError):
        OrgMatchConfig.model_validate({"mode": "department", "left_key": "dept", "include_primary_department": True})

    # 即使业务表中把人名放在左键列，employee_no 模式也只精确比对工号，绝不按姓名命中
    df_name = pl.DataFrame({"collect_id": ["R1"], "handler": ["张敏"], "price": [10.0]})
    node = OrgMatchNode(
        id="m",
        type="org_match",
        config_version=1,
        config=OrgMatchConfig(mode="employee_no", left_key="handler"),
    )
    lookup = pl.DataFrame(
        {"_match_key": ["001"], "employee_no": ["001"], "employee_name": ["张敏"]},
        schema={"_match_key": pl.String, "employee_no": pl.String, "employee_name": pl.String},
    )
    res = apply_org_match(node, State(_business_view(df_name)), lookup)
    assert res.visible(False).to_dicts()[0]["matched_employee_name"] is None

    # 数值型左键列必须被拒绝（防止前导零 "001" -> 1 被吞掉）
    df_int = pl.DataFrame({"collect_id": ["R1"], "emp_int": [1], "price": [10.0]})
    node_int = OrgMatchNode(
        id="m_int",
        type="org_match",
        config_version=1,
        config=OrgMatchConfig(mode="employee_no", left_key="emp_int"),
    )
    with pytest.raises(OrgMatchError) as err:
        apply_org_match(node_int, State(_business_view(df_int)), lookup)
    assert err.value.code == "org_match_key_type"


def test_org_match_ambiguous_same_name_departments_and_duplicate_right_key() -> None:
    """反例：不同父部门下同名部门禁止静默选取；右表重复键禁止展开倍增行数。"""
    df = pl.DataFrame(
        {
            "collect_id": ["R1", "R2"],
            "dept_name": ["市场组", "财务部"],
            "price": [10.0, 20.0],
        }
    )
    dept_lookup = pl.DataFrame(
        {
            "_match_key": ["市场组", "市场组", "财务部"],
            "department_id": ["dept-east-ops", "dept-south-ops", "dept-fin"],
            "department_name": ["市场组", "市场组", "财务部"],
            "parent_department_name": ["华东大区", "华南大区", "总部"],
        },
        schema={
            "_match_key": pl.String,
            "department_id": pl.String,
            "department_name": pl.String,
            "parent_department_name": pl.String,
        },
    )

    # 1. 默认 reject 模式：硬拦截报错，绝不静默选第一个
    reject_node = OrgMatchNode(
        id="m_dept",
        type="org_match",
        config_version=1,
        config=OrgMatchConfig(
            mode="department",
            left_key="dept_name",
            department_match_by="name",
            on_conflict="reject",
        ),
    )
    with pytest.raises(OrgMatchError) as err:
        apply_org_match(reject_node, State(_business_view(df)), dept_lookup)
    assert err.value.code == "org_match_ambiguous_department"

    # 2. mark_pending 模式：不倍增行数、不静默选取，冲突行置空并标为 pending_review
    pending_node = OrgMatchNode(
        id="m_dept_pending",
        type="org_match",
        config_version=1,
        config=OrgMatchConfig(
            mode="department",
            left_key="dept_name",
            department_match_by="name",
            on_conflict="mark_pending",
        ),
    )
    res = apply_org_match(pending_node, State(_business_view(df)), dept_lookup)
    rows = res.visible(False).to_dicts()
    assert len(rows) == 2
    assert sum(float(r["price"]) for r in rows) == pytest.approx(30.0)
    assert rows[0]["matched_department_id"] is None
    assert rows[0]["matched_department_name"] is None
    assert rows[0]["matched_match_status"] == "pending_review"
    assert rows[1]["matched_department_id"] == "dept-fin"
    assert rows[1]["matched_parent_department_name"] == "总部"
    assert rows[1]["matched_match_status"] == "matched"

    # 3. 工号查找表出现重复右键：reject 直接阻断，mark_pending 不倍增且置 pending_review
    emp_df = pl.DataFrame({"collect_id": ["R1"], "emp_no": ["001"], "price": [100.0]})
    dup_emp_lookup = pl.DataFrame(
        {"_match_key": ["001", "001"], "employee_no": ["001", "001"], "employee_name": ["甲", "乙"]},
        schema={"_match_key": pl.String, "employee_no": pl.String, "employee_name": pl.String},
    )
    emp_reject = OrgMatchNode(
        id="m_emp_r",
        type="org_match",
        config_version=1,
        config=OrgMatchConfig(mode="employee_no", left_key="emp_no", on_conflict="reject"),
    )
    with pytest.raises(OrgMatchError) as dup_err:
        apply_org_match(emp_reject, State(_business_view(emp_df)), dup_emp_lookup)
    assert dup_err.value.code == "org_match_duplicate_key"

    emp_pending = OrgMatchNode(
        id="m_emp_p",
        type="org_match",
        config_version=1,
        config=OrgMatchConfig(mode="employee_no", left_key="emp_no", on_conflict="mark_pending"),
    )
    pending_emp_rows = (
        apply_org_match(emp_pending, State(_business_view(emp_df)), dup_emp_lookup).visible(False).to_dicts()
    )
    assert len(pending_emp_rows) == 1
    assert pending_emp_rows[0]["price"] == pytest.approx(100.0)
    assert pending_emp_rows[0]["matched_employee_name"] is None
    assert pending_emp_rows[0]["matched_match_status"] == "pending_review"


def test_org_match_transfer_preserves_historical_department_and_blocks_overwrite() -> None:
    """员工调岗：保留左表历史经办部门列，独立输出当前主部门列；列名碰撞直接阻断严禁覆盖。"""
    df = pl.DataFrame(
        {
            "collect_id": ["T1", "T2"],
            "collector_emp_no": ["001", "001"],
            "recorded_department_name": ["旧华北大区", "华东大区"],
            "price": [18.0, 22.0],
        }
    )
    lookup = pl.DataFrame(
        {
            "_match_key": ["001"],
            "employee_no": ["001"],
            "employee_name": ["张敏"],
            "current_primary_department": ["华东大区"],
        },
        schema={
            "_match_key": pl.String,
            "employee_no": pl.String,
            "employee_name": pl.String,
            "current_primary_department": pl.String,
        },
    )
    node = OrgMatchNode(
        id="m_transfer",
        type="org_match",
        config_version=1,
        config=OrgMatchConfig(
            mode="employee_no",
            left_key="collector_emp_no",
            include_primary_department=True,
            output_prefix="org",
        ),
    )
    rows = apply_org_match(node, State(_business_view(df)), lookup).visible(False).to_dicts()
    assert rows[0]["recorded_department_name"] == "旧华北大区"
    assert rows[0]["org_current_primary_department"] == "华东大区"
    assert rows[1]["recorded_department_name"] == "华东大区"
    assert rows[1]["org_current_primary_department"] == "华东大区"

    # 若左表已有同名列，严禁静默覆盖
    df_collide = df.with_columns(pl.lit("历史值").alias("org_current_primary_department"))
    with pytest.raises(OrgMatchError) as err:
        apply_org_match(node, State(_business_view(df_collide)), lookup)
    assert err.value.code == "org_match_column_conflict"


def test_org_match_blocks_person_related_upstream_and_propagates_restricted_flag() -> None:
    """涉人上游禁止接入 org_match；非涉人经 org_match 后自动标记 restricted 且不可清除。"""
    ds_id = uuid4()
    person_view = replace(source(5).view, authorized_departments=frozenset({"private_a", "private_b"}))
    node = OrgMatchNode(
        id="m",
        type="org_match",
        config_version=1,
        config=OrgMatchConfig(mode="employee_no", left_key="department_name"),
    )
    plan = Plan.model_validate(
        {
            "schema_version": 2,
            "nodes": [
                {"id": "src", "type": "dataset", "config_version": 1, "config": {"dataset_id": ds_id}},
                node.model_dump(mode="python"),
            ],
            "edges": [_edge("src", "m")],
        }
    )
    g = PlanGraph(plan)
    g.validate({ds_id: person_view}, [], None, LIMITS)
    assert g.issues
    assert g.issues[0].code == "person_filter_forbidden"

    # 非涉人业务表经 org_match 后，PortState 带有 restricted=True
    df = pl.DataFrame({"emp_no": ["001"], "price": [10.0]})
    plan_ok = Plan.model_validate(
        {
            "schema_version": 2,
            "nodes": [
                {"id": "src", "type": "dataset", "config_version": 1, "config": {"dataset_id": ds_id}},
                {
                    "id": "m",
                    "type": "org_match",
                    "config_version": 1,
                    "config": {"mode": "employee_no", "left_key": "emp_no"},
                },
            ],
            "edges": [_edge("src", "m")],
        }
    )
    g_ok = PlanGraph(plan_ok)
    g_ok.validate({ds_id: _business_view(df, dataset_id=ds_id)}, [], None, LIMITS)
    assert not g_ok.issues
    assert g_ok.states["m", "output"].restricted is True
    assert g_ok.states["m", "output"].person_related is False


def test_org_match_isolated_worker_execution_and_partial_visibility_indistinguishable() -> None:
    """隔离进程端到端验证：未授权工号与不存在工号输出完全一致（均为 null），不泄露隐藏信息。"""
    ds_id = uuid4()
    df = pl.DataFrame(
        {
            "collect_id": ["R1", "R2", "R3"],
            "emp_no": ["001", "002", "999"],  # 001 可见、002 属未授权部门、999 不存在
            "price": [10.0, 20.0, 30.0],
        }
    )
    # 模拟 org_match_service 仅加载当前运行者已授权范围（仅 001）
    authorized_only = pl.DataFrame(
        {"_match_key": ["001"], "employee_no": ["001"], "employee_name": ["授权员工"]},
        schema={"_match_key": pl.String, "employee_no": pl.String, "employee_name": pl.String},
    )
    plan = Plan.model_validate(
        {
            "schema_version": 2,
            "nodes": [
                {"id": "src", "type": "dataset", "config_version": 1, "config": {"dataset_id": ds_id}},
                {
                    "id": "m",
                    "type": "org_match",
                    "config_version": 1,
                    "config": {"mode": "employee_no", "left_key": "emp_no", "on_conflict": "mark_pending"},
                },
            ],
            "edges": [_edge("src", "m")],
        }
    )
    views = {ds_id: _business_view(df, dataset_id=ds_id)}
    g = PlanGraph(plan)
    match_node = plan.nodes[1]
    assert isinstance(match_node, OrgMatchNode)
    g.validate(views, [], None, LIMITS, org_lookups={"m": empty_org_lookup(match_node.config)})
    assert not g.issues
    outputs = run_isolated(
        Job(LIMITS),
        g,
        views,
        Execution(
            tenant=TENANT_A,
            account=uuid4(),
            employee=uuid4(),
            policy=1,
            config=(1, 1),
            dataset_versions={ds_id: 1},
            views=views,
            values={},
            threshold=5,
            mode="run",
            org_lookups={"m": authorized_only},
        ).scope,
        None,
        lambda *_: None,
        org_lookups={"m": authorized_only},
    )
    rows = outputs["m", "output"].visible(False).to_dicts()
    assert len(rows) == 3
    # 未授权工号 002 与不存在工号 999 的匹配结果完全一致，绝不区分无权 vs 不存在
    r2_match = {k: v for k, v in rows[1].items() if k.startswith("matched_")}
    r3_match = {k: v for k, v in rows[2].items() if k.startswith("matched_")}
    assert (
        r2_match
        == r3_match
        == {
            "matched_employee_no": None,
            "matched_employee_name": None,
            "matched_match_status": "unmatched",
        }
    )
