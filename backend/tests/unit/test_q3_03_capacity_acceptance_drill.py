"""Q3-03（#388）真实执行链路千万行容量验收工具与闭式真值、并发、取消、限额保护单元测试。"""

from __future__ import annotations

import os
from fractions import Fraction
from pathlib import Path

import pytest

from scripts.q3_03_capacity_acceptance_drill import (
    DEFAULT_SEED,
    SourceKind,
    _verify_brand_rows,
    closed_form_market_truth,
    run_concurrency_probe,
    run_limit_protection_probes,
    run_mid_run_cancel_probe,
    run_scale_benchmark,
)


def test_closed_form_market_truth_exact_fraction_matches_golden_ratios() -> None:
    """固定种子闭式 Fraction 真值核对：B0 组记录均价精确 20.0、门店等权均价精确 22.5。"""
    truth_100k = closed_form_market_truth(100_000, duplicate_rate=0.2)
    assert truth_100k.input_rows == 100_000
    assert truth_100k.unique_rows == 80_000
    assert truth_100k.duplicate_rows == 20_000
    assert len(truth_100k.brands) == 5

    # 当 unique_rows 为 3000 的整数倍（如 30,000）时，B0..B4 精确等于 20+b 与 22.5+b
    truth_exact = closed_form_market_truth(37_500, duplicate_rate=0.2)
    assert truth_exact.unique_rows == 30_000
    for b in range(5):
        bt = truth_exact.brands[f"B{b}"]
        assert bt.quote_count == 6_000
        assert bt.store_count == 200
        assert bt.record_avg == Fraction(20 + b, 1)
        assert bt.equal_weight_avg == Fraction(45 + 2 * b, 2)

    # 10,000,000 行闭式真值毫秒级精确计算（绝不依赖浮点累加）
    truth_10m = closed_form_market_truth(10_000_000, duplicate_rate=0.2)
    assert truth_10m.unique_rows == 8_000_000
    assert sum(bt.quote_count for bt in truth_10m.brands.values()) == 8_000_000
    assert all(bt.store_count == 200 for bt in truth_10m.brands.values())
    assert truth_10m.brands["B0"].equal_weight_avg > truth_10m.brands["B0"].record_avg


def test_verify_brand_rows_rejects_non_finite_values_and_duplicate_brands() -> None:
    """真值核对反例：必须显式拒绝 NaN/Inf 非有限值与重复品牌行，避免浮点比较或字典覆盖误判。"""
    truth = closed_form_market_truth(37_500, duplicate_rate=0.2)
    valid_rec = [
        {"brand": brand, "quote_count": bt.quote_count, "record_avg_price": float(bt.record_avg)}
        for brand, bt in sorted(truth.brands.items())
    ]
    valid_eq = [
        {"brand": brand, "store_count": bt.store_count, "equal_weight_avg": float(bt.equal_weight_avg)}
        for brand, bt in sorted(truth.brands.items())
    ]

    ok, _ = _verify_brand_rows(valid_rec, valid_eq, truth.unique_rows, truth)
    assert ok is True

    # 反例 1：NaN 非有限值不得绕过 abs(nan - exp) > 1e-12
    nan_rec = [dict(r) for r in valid_rec]
    nan_rec[0]["record_avg_price"] = float("nan")
    ok_nan, _ = _verify_brand_rows(nan_rec, valid_eq, truth.unique_rows, truth)
    assert ok_nan is False

    # 反例 2：Inf 非有限值必须拒绝
    inf_eq = [dict(r) for r in valid_eq]
    inf_eq[0]["equal_weight_avg"] = float("inf")
    ok_inf, _ = _verify_brand_rows(valid_rec, inf_eq, truth.unique_rows, truth)
    assert ok_inf is False

    # 反例 3：重复品牌行（即便尾行值恰好等于真值，不得静默覆盖旧行放行）
    dup_rec = [{"brand": "B0", "quote_count": 1, "record_avg_price": 999.0}, *valid_rec]
    ok_dup_rec, _ = _verify_brand_rows(dup_rec, valid_eq, truth.unique_rows, truth)
    assert ok_dup_rec is False

    dup_eq = [{"brand": "B0", "store_count": 1, "equal_weight_avg": 999.0}, *valid_eq]
    ok_dup_eq, _ = _verify_brand_rows(valid_rec, dup_eq, truth.unique_rows, truth)
    assert ok_dup_eq is False


@pytest.mark.parametrize("source_kind", ["parquet", "csv"])
def test_real_isolated_ooc_canvas_benchmark_100k_verifies_fraction_truth_and_telemetry(
    tmp_path: Path,
    source_kind: SourceKind,
) -> None:
    """10 万行持久文件（Parquet / CSV）走真实 Job + isolated_plan.run(plan_ooc)，核对闭式真值、分阶段耗时与零残留。"""
    result = run_scale_benchmark(
        scale_rows=100_000,
        source_kind=source_kind,
        work_root=tmp_path,
        memory_mb=256,
        spill_max_mb=512,
        timeout_seconds=60.0,
        threads=2,
        seed=DEFAULT_SEED,
    )
    assert result.passed is True
    assert result.worker_kind == "plan_ooc"
    assert result.truth_verified is True
    assert result.dedup_row_count == 80_000
    assert result.prepare_seconds >= 0.0
    assert result.execute_seconds > 0.0
    assert result.worker_baseline_rss_bytes > 0
    assert result.peak_worker_rss_bytes >= result.worker_baseline_rss_bytes
    assert result.workspace_cleaned is True
    assert result.worker_pids
    for pid in result.worker_pids:
        with pytest.raises(ProcessLookupError):
            os.killpg(pid, 0)


def test_real_isolated_ooc_concurrency_cancel_and_limit_probes_clean_zero_residue(tmp_path: Path) -> None:
    """真实隔离链路下的并发执行、Job.cancel() 中途取消与三类资源超限保护全部通过且零残留、零僵尸。"""
    conc = run_concurrency_probe(
        scale_rows=100_000,
        concurrency=2,
        work_root=tmp_path / "conc",
        memory_mb=256,
        spill_max_mb=512,
        timeout_seconds=60.0,
        threads=2,
    )
    assert conc.passed is True
    assert conc.completed_jobs == 2
    assert conc.all_verified is True
    assert conc.all_workspaces_cleaned is True
    assert conc.fairness_limit_enforced is True
    assert conc.truly_overlapped is True
    assert conc.overlap_seconds > 0.0

    cancel = run_mid_run_cancel_probe(
        scale_rows=200_000,
        work_root=tmp_path / "cancel",
        memory_mb=256,
        spill_max_mb=512,
        timeout_seconds=60.0,
        threads=2,
    )
    assert cancel.passed is True
    assert cancel.cancelled is True
    assert cancel.workspace_cleaned is True
    assert cancel.all_workers_reaped is True
    assert 0.0 <= cancel.cancel_latency_seconds < 5.0

    limits_res = run_limit_protection_probes(
        work_root=tmp_path / "limits",
        threads=1,
    )
    assert limits_res.passed is True
    assert limits_res.spill_cap_triggered is True
    assert "外存临时目录超过容量上限" in limits_res.spill_cap_error
    assert limits_res.spill_cap_cleaned is True
    assert limits_res.timeout_triggered is True
    assert "超时" in limits_res.timeout_error
    assert limits_res.timeout_cleaned is True
    assert limits_res.memory_cap_triggered is True
    assert "工作内存超过上限" in limits_res.memory_cap_error
    assert limits_res.memory_cap_cleaned is True
