"""第一阶段市场采集金标准、引擎双分支复算与固定种子规模基准单元测试（P1-03 / #310）。"""

import json
import subprocess
import sys
from uuid import UUID, uuid4

import pytest

from app.engine.analytics.execution import Execution
from app.engine.analytics.graph import PlanGraph
from app.engine.analytics.isolated_plan import run as run_isolated
from app.engine.analytics.isolation import Job
from app.engine.analytics.nodes import ExcelNode
from app.engine.analytics.plan import Plan
from app.engine.analytics.sandbox import Limits, View
from app.modules.analysis.market_baseline import (
    GoldenExpectation,
    compute_dual_branch_averages,
    golden_edge_case_tables,
    golden_excel_view,
    golden_market_batches,
    run_cancellation_probe,
    run_market_scale_benchmark,
)


def test_golden_market_batches_dual_branch_matches_hand_calculated_truth() -> None:
    expected = GoldenExpectation()
    batch_a, batch_b = golden_market_batches()
    actual = compute_dual_branch_averages(batch_a, batch_b)

    assert actual["deduplicated_rows"] == expected.deduplicated_rows
    assert actual["total_price"] == pytest.approx(expected.total_price)
    assert actual["record_avg_price"] == pytest.approx(expected.record_avg_price)
    assert dict(actual["store_avg_prices"]) == dict(expected.store_avg_prices)
    assert actual["equal_weight_store_avg_price"] == pytest.approx(expected.equal_weight_store_avg_price)


def test_golden_market_batches_invariant_under_column_reversal_and_without_collector() -> None:
    expected = GoldenExpectation()
    for kwargs in (
        {"reverse_columns": True, "include_collector": True},
        {"reverse_columns": False, "include_collector": False},
        {"reverse_columns": True, "include_collector": False},
    ):
        batch_a, batch_b = golden_market_batches(**kwargs)
        actual = compute_dual_branch_averages(batch_a, batch_b)
        assert actual["deduplicated_rows"] == expected.deduplicated_rows
        assert actual["total_price"] == pytest.approx(expected.total_price)
        assert actual["record_avg_price"] == pytest.approx(expected.record_avg_price)
        assert actual["equal_weight_store_avg_price"] == pytest.approx(expected.equal_weight_store_avg_price)


def test_golden_market_batches_with_other_region_and_edge_case_tables() -> None:
    _batch_a, batch_b = golden_market_batches(include_other_region=True)
    assert batch_b.height == 3
    assert set(batch_b["city"].to_list()) == {"华东一城", "华南二城"}

    edges = golden_edge_case_tables()
    assert edges["duplicate_name_departments"]["department_name"].to_list() == ["市场组", "市场组"]
    assert edges["duplicate_name_departments"]["parent_department_name"].n_unique() == 2
    assert edges["duplicate_name_employees"]["display_name"].to_list() == ["张敏", "张敏"]
    assert edges["duplicate_right_key_lookup"].filter(edges["duplicate_right_key_lookup"]["store"] == "甲").height == 2
    assert edges["cross_tenant_same_emp_no"]["employee_no"].to_list() == ["001", "001"]
    assert edges["cross_tenant_same_emp_no"]["tenant_code"].n_unique() == 2


def test_current_engine_runs_golden_dual_branch_without_department_or_collector() -> None:
    """验证当前分析引擎在无部门/无经办列的两批自由采集表上可双分支精准复算出 20.0 与 22.5。"""
    batch_a, batch_b = golden_market_batches(include_collector=False)
    view_a = golden_excel_view(batch_a)
    view_b = golden_excel_view(batch_b)
    cols = {c: ("measure" if c == "price" else "dimension") for c in batch_a.columns}

    plan = Plan.model_validate(
        {
            "schema_version": 2,
            "nodes": [
                {"id": "batch_a", "type": "excel", "config_version": 1, "config": {"columns": cols}},
                {"id": "batch_b", "type": "excel", "config_version": 1, "config": {"columns": cols}},
                {"id": "merged", "type": "union", "config_version": 1, "config": {}},
                {
                    "id": "dedup",
                    "type": "deduplicate",
                    "config_version": 1,
                    "config": {"keys": ["collect_id"], "order_by": "batch", "descending": False},
                },
                {
                    "id": "record_avg",
                    "type": "aggregate",
                    "config_version": 1,
                    "config": {
                        "groups": [],
                        "measures": [
                            {"op": "count", "column": None, "alias": "records"},
                            {"op": "sum", "column": "price", "alias": "total_price"},
                            {"op": "avg", "column": "price", "alias": "record_avg_price"},
                        ],
                    },
                },
                {
                    "id": "by_store",
                    "type": "aggregate",
                    "config_version": 1,
                    "config": {
                        "groups": ["store"],
                        "measures": [{"op": "avg", "column": "price", "alias": "store_avg_price"}],
                    },
                },
                {
                    "id": "equal_weight",
                    "type": "aggregate",
                    "config_version": 1,
                    "config": {
                        "groups": [],
                        "measures": [{"op": "avg", "column": "store_avg_price", "alias": "equal_weight_avg"}],
                    },
                },
            ],
            "edges": [
                {
                    "id": "e1",
                    "source": "batch_a",
                    "source_port": "output",
                    "target": "merged",
                    "target_port": "main",
                    "ordinal": 0,
                },
                {
                    "id": "e2",
                    "source": "batch_b",
                    "source_port": "output",
                    "target": "merged",
                    "target_port": "main",
                    "ordinal": 1,
                },
                {
                    "id": "e3",
                    "source": "merged",
                    "source_port": "output",
                    "target": "dedup",
                    "target_port": "main",
                    "ordinal": 0,
                },
                {
                    "id": "e4",
                    "source": "dedup",
                    "source_port": "output",
                    "target": "record_avg",
                    "target_port": "main",
                    "ordinal": 0,
                },
                {
                    "id": "e5",
                    "source": "dedup",
                    "source_port": "output",
                    "target": "by_store",
                    "target_port": "main",
                    "ordinal": 0,
                },
                {
                    "id": "e6",
                    "source": "by_store",
                    "source_port": "output",
                    "target": "equal_weight",
                    "target_port": "main",
                    "ordinal": 0,
                },
            ],
        }
    )

    node_a, node_b = plan.nodes[0], plan.nodes[1]
    assert isinstance(node_a, ExcelNode)
    assert isinstance(node_b, ExcelNode)
    sources: dict[UUID, View] = {
        node_a.source_id: view_a,
        node_b.source_id: view_b,
    }
    limits = Limits(threshold=5, memory_mb=512, threads=2, timeout_seconds=10, max_rows=1000, source_max_rows=100_000)
    graph = PlanGraph(plan)
    graph.validate(sources, [], None, limits)
    assert graph.issues == []

    execution = Execution(
        tenant=uuid4(),
        account=uuid4(),
        employee=uuid4(),
        policy=1,
        config=(1, 1),
        dataset_versions=dict.fromkeys(sources, 1),
        views=sources,
        values={},
        threshold=limits.threshold,
        mode="run",
    )
    outputs = run_isolated(Job(limits), graph, sources, execution.scope, None, lambda *_: None)

    rec_frame = outputs[("record_avg", "output")].view.frame
    store_frame = outputs[("by_store", "output")].view.frame.sort("store")
    eq_frame = outputs[("equal_weight", "output")].view.frame

    assert rec_frame["records"].to_list() == [3]
    assert rec_frame["total_price"].to_list() == [pytest.approx(60.0)]
    assert rec_frame["record_avg_price"].to_list() == [pytest.approx(20.0)]
    assert dict(zip(store_frame["store"].to_list(), store_frame["store_avg_price"].to_list(), strict=True)) == {
        "甲": pytest.approx(15.0),
        "乙": pytest.approx(30.0),
    }
    assert eq_frame["equal_weight_avg"].to_list() == [pytest.approx(22.5)]


def test_scale_benchmark_100k_and_cancellation_probe() -> None:
    # 在独立子进程运行 10 万行基准，避免同一 pytest worker 历史测试拉高 ru_maxrss 导致误判。
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import dataclasses, json; "
                "from app.modules.analysis.market_baseline import run_market_scale_benchmark; "
                "print(json.dumps(dataclasses.asdict(run_market_scale_benchmark(100_000)), ensure_ascii=False))"
            ),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    result = json.loads(proc.stdout.strip().splitlines()[-1])
    assert result["truth_verified"] is True
    assert result["deduplicated_rows"] == 80_000
    assert result["joined_matched_rows"] == 80_000
    assert result["record_avg_price"] != result["equal_weight_store_avg_price"]
    assert result["exceeds_current_source_row_limit"] is False
    assert result["meets_current_limits"] is True
    assert "达标" in result["compliance_verdict"]
    assert result["concurrency"] == "single_process_single_task (1)"
    assert result["peak_rss_mb"] > 0

    # 进程内轻量调用路径仍确保函数接口与真值校验正常。
    in_proc = run_market_scale_benchmark(1_000)
    assert in_proc.truth_verified is True

    cancel = run_cancellation_probe(rows_input=100_000)
    assert cancel.terminated_cleanly is True
    assert cancel.cancelled_in_seconds < 5.0
