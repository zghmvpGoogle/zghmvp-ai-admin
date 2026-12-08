"""月度考核标准答案回归测试（INV-6）。

严禁修改本目录下已提交的 expected.json 标准答案来让测试通过；
任何引擎或公式改动都必须保证全部历史月份（2026_10）与新月份（2026_11）输出与标准答案 100% 一致。
"""

import json
from pathlib import Path

import polars as pl
import pytest

from app.engine.formulas import FormulaDefinition
from app.engine.runner import run_assessment
from app.engine.sources import validate_assessment_input, write_parquet_snapshot

GOLDEN_DIR = Path(__file__).resolve().parent


def _run_golden_month(month_dir_name: str, tmp_path: Path) -> tuple[dict[str, object], dict[str, object]]:
    month_dir = GOLDEN_DIR / month_dir_name
    formula = FormulaDefinition.model_validate_json((month_dir / "formula.json").read_text(encoding="utf-8"))
    raw_rows = json.loads((month_dir / "input.json").read_text(encoding="utf-8"))
    expected = json.loads((month_dir / "expected.json").read_text(encoding="utf-8"))

    input_df = pl.DataFrame(raw_rows)
    validation_report = validate_assessment_input(input_df, formula)
    assert validation_report.ok, f"{month_dir_name} 输入校验意外失败：{validation_report.issues}"

    snapshot_file = tmp_path / f"{month_dir_name}_snapshot.parquet"
    archived = write_parquet_snapshot(input_df, snapshot_file)
    result = run_assessment(formula, snapshot_file, expected_sha256=archived.sha256)
    actual = result.model_dump(mode="json", exclude={"snapshot_sha256"})
    return actual, expected


@pytest.mark.parametrize("month_dir_name", ["2026_10", "2026_11"])
def test_golden_monthly_assessment_matches_committed_answers(month_dir_name: str, tmp_path: Path) -> None:
    """逐月核对单计划 Polars 计算结果与已签定标准答案完全一致（含中间轨迹与并列排名）。"""
    actual, expected = _run_golden_month(month_dir_name, tmp_path)
    assert actual == expected


def test_running_new_month_does_not_alter_historical_golden_results(tmp_path: Path) -> None:
    """在同一进程内先运行 2026_11 新方案后再重跑 2026_10 历史基线，历史结果保持 100% 不变。"""
    actual_nov, expected_nov = _run_golden_month("2026_11", tmp_path / "nov")
    actual_oct, expected_oct = _run_golden_month("2026_10", tmp_path / "oct")
    assert actual_nov == expected_nov
    assert actual_oct == expected_oct
