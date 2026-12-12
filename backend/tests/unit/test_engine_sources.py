"""计算引擎数据层单元测试（INV-5）：沙箱 DuckDB 安全边界、四维输入校验中文报告与 Parquet SHA-256 防篡改。"""

import json
from pathlib import Path

import polars as pl
import pytest

from app.engine.analytics.readonly_pg import DuckDBQueryTimeoutError, DuckDBSourceError
from app.engine.formulas import FormulaDefinition
from app.engine.runner import run_assessment
from app.engine.sources import (
    MonthlyBaselineSummary,
    SnapshotIntegrityError,
    ValidationDimension,
    execute_readonly_fetch_preview,
    extract_and_aggregate,
    validate_assessment_input,
    validate_readonly_fetch_sql,
    verify_and_scan_parquet,
    write_parquet_snapshot,
)

GOLDEN_OCT_DIR = Path(__file__).resolve().parents[1] / "golden" / "2026_10"


def _load_oct_formula() -> FormulaDefinition:
    return FormulaDefinition.model_validate_json((GOLDEN_OCT_DIR / "formula.json").read_text(encoding="utf-8"))


def _load_oct_df() -> pl.DataFrame:
    rows = json.loads((GOLDEN_OCT_DIR / "input.json").read_text(encoding="utf-8"))
    return pl.DataFrame(rows)


def test_sandboxed_duckdb_aggregates_tables_and_blocks_external_access_and_writes() -> None:
    """验证零外网沙箱 DuckDB 可执行多表关联月度聚合，并严格拦截宿主机文件读取与非 SELECT SQL。"""
    sales_df = pl.DataFrame(
        {
            "employee_no": ["E101", "E101", "E102"],
            "department_code": ["D1", "D1", "D2"],
            "effective_month": ["2026-10", "2026-10", "2026-10"],
            "amount": [60000.0, 65000.0, 90000.0],
        }
    )
    target_df = pl.DataFrame(
        {
            "employee_no": ["E101", "E102"],
            "effective_month": ["2026-10", "2026-10"],
            "sales_target": [100000.0, 100000.0],
        }
    )

    out = extract_and_aggregate(
        aggregation_sql="""
            SELECT
                s.employee_no,
                MIN(s.department_code) AS department_code,
                SUM(s.amount) AS sales_actual,
                MAX(t.sales_target) AS sales_target
            FROM raw_sales s
            JOIN raw_targets t
              ON s.employee_no = t.employee_no AND s.effective_month = t.effective_month
            WHERE s.effective_month = $effective_month
            GROUP BY s.employee_no
            ORDER BY s.employee_no ASC
        """,
        effective_month="2026-10",
        tables={"raw_sales": sales_df, "raw_targets": target_df},
    )
    assert out.to_dicts() == [
        {"employee_no": "E101", "department_code": "D1", "sales_actual": 125000.0, "sales_target": 100000.0},
        {"employee_no": "E102", "department_code": "D2", "sales_actual": 90000.0, "sales_target": 100000.0},
    ]

    # 外部文件访问必须被 enable_external_access=False 拦截
    with pytest.raises(DuckDBSourceError, match="沙箱安全策略拦截"):
        extract_and_aggregate(
            aggregation_sql="SELECT * FROM read_csv('/etc/hosts')",
            effective_month="2026-10",
        )

    # 非 SELECT 语句与多语句必须被拦截
    with pytest.raises(DuckDBSourceError, match="禁止"):
        extract_and_aggregate(
            aggregation_sql="SELECT 1; DROP TABLE raw_sales",
            effective_month="2026-10",
            tables={"raw_sales": sales_df},
        )
    with pytest.raises(DuckDBSourceError, match="SELECT 或 WITH"):
        extract_and_aggregate(
            aggregation_sql="INSTALL postgres",
            effective_month="2026-10",
        )


def test_sql_lexical_scanner_blocks_comment_quote_reversal_and_allows_tab_whitespace() -> None:
    """R1 回归（Blocker 4）：拦截引号内注释符错位注入、美元引号与未闭合字面量，兼容制表符分隔 SELECT/WITH。"""
    sales_df = pl.DataFrame({"employee_no": ["E101"], "amount": [100.0]})

    # 1) 单引号内包含 -- 或 /* 随后接分号与 DROP VIEW：单遍词法扫描绝不可误把后续语句当注释吞掉
    with pytest.raises(DuckDBSourceError, match=r"分号|禁止"):
        extract_and_aggregate(
            aggregation_sql="SELECT '--'; DROP VIEW raw_sales",
            effective_month="2026-10",
            tables={"raw_sales": sales_df},
        )
    with pytest.raises(DuckDBSourceError, match=r"分号|禁止"):
        extract_and_aggregate(
            aggregation_sql="SELECT '/*'; DROP VIEW raw_sales; -- */",
            effective_month="2026-10",
            tables={"raw_sales": sales_df},
        )

    # 2) 美元引号字面量与未闭合引号/块注释一律拒绝
    for bad_sql, pattern in (
        ("SELECT $$hello$$", "美元引号"),
        ("SELECT $tag$hello$tag$", "美元引号"),
        ("SELECT 'unclosed_string", "未闭合的单引号"),
        ('SELECT "unclosed_ident FROM raw_sales', "未闭合的双引号"),
        ("SELECT 1 /* unclosed block comment", "未闭合的块注释"),
    ):
        with pytest.raises(DuckDBSourceError, match=pattern):
            extract_and_aggregate(
                aggregation_sql=bad_sql,
                effective_month="2026-10",
                tables={"raw_sales": sales_df},
            )

    # 3) 合法制表符分隔 SELECT / WITH 及无注入的 '--literal' 字符串均正常执行
    tab_out = extract_and_aggregate(
        aggregation_sql="SELECT\t'--safe_tag' AS note, employee_no, amount FROM raw_sales",
        effective_month="2026-10",
        tables={"raw_sales": sales_df},
    )
    assert tab_out.to_dicts() == [{"note": "--safe_tag", "employee_no": "E101", "amount": 100.0}]

    with_tab_out = extract_and_aggregate(
        aggregation_sql="WITH\tcte AS (SELECT employee_no, amount FROM raw_sales) SELECT\t* FROM cte",
        effective_month="2026-10",
        tables={"raw_sales": sales_df},
    )
    assert with_tab_out.to_dicts() == [{"employee_no": "E101", "amount": 100.0}]


def test_four_dimension_input_validator_returns_structured_chinese_issues() -> None:
    """验证四维校验（缺列/错类型、越界/空值/NaN、重复工号、环比波动）全部返回清晰简体中文问题清单。"""
    formula = _load_oct_formula()

    # 1) 结构与类型错误：缺少 billed_amount 且 sales_actual 错为字符串
    bad_schema_df = pl.DataFrame(
        {
            "employee_no": ["E101"],
            "department_code": ["D1"],
            "sales_actual": ["not_a_number"],
            "sales_target": [100000.0],
            "bonus_points": [0.0],
            "collected_amount": [90000.0],
        }
    )
    rep_schema = validate_assessment_input(bad_schema_df, formula)
    assert not rep_schema.ok
    assert any(
        issue.dimension is ValidationDimension.SCHEMA
        and issue.code == "missing_required_column"
        and issue.column == "billed_amount"
        and "缺少必填输入列" in issue.message
        for issue in rep_schema.issues
    )
    assert any(
        issue.dimension is ValidationDimension.SCHEMA
        and issue.code == "column_type_mismatch"
        and issue.column == "sales_actual"
        and "数据类型不符" in issue.message
        for issue in rep_schema.issues
    )

    # 2) 数值范围、空值、NaN 与重复工号
    bad_values_df = pl.DataFrame(
        {
            "employee_no": ["E101", "E101", "E102"],
            "department_code": ["D1", "D1", ""],
            "sales_actual": [-100.0, float("nan"), 10000.0],
            "sales_target": [100000.0, 100000.0, 100000.0],
            "bonus_points": [80.0, 0.0, 0.0],
            "collected_amount": [90000.0, 90000.0, 90000.0],
            "billed_amount": [100000.0, 100000.0, 100000.0],
        }
    )
    rep_vals = validate_assessment_input(bad_values_df, formula)
    assert not rep_vals.ok
    issue_codes = {(i.dimension, i.code, i.column) for i in rep_vals.issues}
    assert (ValidationDimension.VALUE_BOUNDS, "below_min_value", "sales_actual") in issue_codes
    assert (ValidationDimension.VALUE_BOUNDS, "non_finite_value", "sales_actual") in issue_codes
    assert (ValidationDimension.VALUE_BOUNDS, "above_max_value", "bonus_points") in issue_codes
    assert (ValidationDimension.VALUE_BOUNDS, "null_or_blank_value", "department_code") in issue_codes
    assert (ValidationDimension.DUPLICATE_KEY, "duplicate_employee_key", "employee_no") in issue_codes
    dup_issue = next(i for i in rep_vals.issues if i.code == "duplicate_employee_key")
    assert dup_issue.sample_keys == ["E101"]
    assert "重复工号" in dup_issue.message

    # 3) 环比人数与总量异常波动（相对上月基线）
    good_df = _load_oct_df()
    prev_baseline = MonthlyBaselineSummary(
        effective_month="2026-09",
        headcount=20,  # 当月 6 人，波动 70% > 30%
        metric_sums={"sales_actual": 200000.0},  # 当月 555000，波动 177.5% > 50%
    )
    rep_drift = validate_assessment_input(good_df, formula, previous_baseline=prev_baseline)
    assert not rep_drift.ok
    drift_codes = {i.code for i in rep_drift.issues if i.dimension is ValidationDimension.MOM_DRIFT}
    assert drift_codes == {"headcount_mom_drift", "metric_sum_mom_drift"}


def test_parquet_snapshot_sha256_detects_tampering(tmp_path: Path) -> None:
    """验证 Parquet 快照写入返回精确 SHA-256，任何字节篡改在扫描与执行阶段均立即拒绝。"""
    formula = _load_oct_formula()
    df = _load_oct_df()
    snap_path = tmp_path / "snapshots" / "2026_10.parquet"
    archived = write_parquet_snapshot(df, snap_path)
    assert archived.row_count == 6
    assert len(archived.sha256) == 64

    # 正常校验通过
    lf = verify_and_scan_parquet(snap_path, expected_sha256=archived.sha256)
    assert lf.collect().height == 6

    # 篡改快照文件末尾 1 字节
    raw_bytes = bytearray(snap_path.read_bytes())
    raw_bytes[-1] ^= 0xFF
    snap_path.write_bytes(bytes(raw_bytes))

    with pytest.raises(SnapshotIntegrityError, match="校验值不匹配"):
        verify_and_scan_parquet(snap_path, expected_sha256=archived.sha256)

    with pytest.raises(SnapshotIntegrityError, match="校验值不匹配"):
        run_assessment(formula, snap_path, expected_sha256=archived.sha256)


def test_validate_readonly_fetch_sql_rejects_unknown_params_and_non_readonly() -> None:
    """校验方案取数 SQL 仅放行单条 SELECT/WITH 及 $effective_month 命名参数。"""
    safe_sql, _ = validate_readonly_fetch_sql(
        "SELECT employee_no, sales_actual FROM monthly_sales WHERE effective_month = $effective_month;"
    )
    assert safe_sql.startswith("SELECT employee_no")
    assert not safe_sql.endswith(";")

    for bad_sql, pattern in (
        ("DELETE FROM monthly_sales", "SELECT 或 WITH"),
        ("UPDATE monthly_sales SET sales_actual = 0", "SELECT 或 WITH"),
        ("SELECT 1; DROP TABLE monthly_sales", "分号|禁止"),
        ("SELECT * FROM monthly_sales WHERE m = $assessment_month", "未支持的命名参数"),
        ("SELECT * FROM monthly_sales WHERE m = $1", "位置参数"),
        ("SELECT $$abc$$", "美元引号"),
        ("   ", "不能为空"),
    ):
        with pytest.raises(DuckDBSourceError, match=pattern):
            validate_readonly_fetch_sql(bad_sql)


def test_execute_readonly_fetch_preview_limit_truncation_and_timeout() -> None:
    """验证取数预览支持 $effective_month 参数绑定、行数截断标记、空集列清单与超时中断。"""
    sales_df = pl.DataFrame(
        {
            "employee_no": ["E101", "E102", "E103", "E104"],
            "effective_month": ["2026-10", "2026-10", "2026-10", "2026-11"],
            "sales_actual": [100.0, 200.0, 300.0, 400.0],
        }
    )

    preview = execute_readonly_fetch_preview(
        fetch_sql=(
            "SELECT employee_no, sales_actual FROM monthly_sales "
            "WHERE effective_month = $effective_month ORDER BY employee_no ASC"
        ),
        effective_month="2026-10",
        limit=2,
        timeout_seconds=5.0,
        tables={"monthly_sales": sales_df},
    )
    assert [c.name for c in preview.columns] == ["employee_no", "sales_actual"]
    assert preview.returned_row_count == 2
    assert preview.limit == 2
    assert preview.truncated is True
    assert preview.rows == [
        {"employee_no": "E101", "sales_actual": 100.0},
        {"employee_no": "E102", "sales_actual": 200.0},
    ]

    # 无匹配行时仍准确返回列清单且不截断
    empty_preview = execute_readonly_fetch_preview(
        fetch_sql="SELECT employee_no, sales_actual FROM monthly_sales WHERE effective_month = $effective_month",
        effective_month="2099-01",
        limit=10,
        timeout_seconds=5.0,
        tables={"monthly_sales": sales_df},
    )
    assert [c.name for c in empty_preview.columns] == ["employee_no", "sales_actual"]
    assert empty_preview.returned_row_count == 0
    assert empty_preview.truncated is False
    assert empty_preview.rows == []

    # 超时查询必须被 DuckDB interrupt 精确中断并抛出 DuckDBQueryTimeoutError
    with pytest.raises(DuckDBQueryTimeoutError, match="超时"):
        execute_readonly_fetch_preview(
            fetch_sql=(
                "SELECT 'E101' AS employee_no, COUNT(*) AS cnt "
                "FROM range(1000000000) a CROSS JOIN range(100) b "
                "WHERE $effective_month = '2026-10'"
            ),
            effective_month="2026-10",
            limit=10,
            timeout_seconds=0.15,
            tables={"monthly_sales": sales_df},
        )


def test_validator_catches_unmatched_employee_nos() -> None:
    """第五维校验：工号对不上本租户系统成员员工时，逐一列出对不上的工号并停止计算。"""
    formula = _load_oct_formula()
    df = pl.DataFrame(
        {
            "employee_no": ["E001", "E999", "E888"],
            "department_code": ["SALES", "SALES", "SALES"],
            "sales_actual": [100.0, 110.0, 90.0],
            "sales_target": [100.0, 100.0, 100.0],
            "collected_amount": [95.0, 95.0, 95.0],
            "billed_amount": [100.0, 100.0, 100.0],
            "bonus_points": [0.0, 0.0, 0.0],
        }
    )
    report = validate_assessment_input(df, formula, active_employee_nos=["E001"])
    assert report.ok is False
    emp_issues = [i for i in report.issues if i.dimension is ValidationDimension.EMPLOYEE_MATCH]
    assert len(emp_issues) == 1
    assert emp_issues[0].code == "unmatched_employee_no"
    assert emp_issues[0].column == "employee_no"
    assert emp_issues[0].affected_count == 2
    assert emp_issues[0].sample_keys == ["E888", "E999"]
    assert "E888" in emp_issues[0].message
    assert "E999" in emp_issues[0].message

    ok_report = validate_assessment_input(df, formula, active_employee_nos=["E001", "E888", "E999"])
    assert ok_report.ok is True
    assert ok_report.issues == []


def test_validator_catches_blank_and_whitespace_padded_employee_nos() -> None:
    """回归校验：空白字符串、仅空格与含首尾空格的工号必须在阶段 2 被 EMPLOYEE_MATCH 拦下，不得流入阶段 3。"""
    formula = _load_oct_formula()
    df = pl.DataFrame(
        {
            "employee_no": ["E001", " E001 ", "", "   "],
            "department_code": ["SALES", "SALES", "SALES", "SALES"],
            "sales_actual": [100.0, 110.0, 90.0, 80.0],
            "sales_target": [100.0, 100.0, 100.0, 100.0],
            "collected_amount": [95.0, 95.0, 95.0, 95.0],
            "billed_amount": [100.0, 100.0, 100.0, 100.0],
            "bonus_points": [0.0, 0.0, 0.0, 0.0],
        }
    )
    report = validate_assessment_input(df, formula, active_employee_nos=["E001"])
    assert report.ok is False
    emp_issues = [i for i in report.issues if i.dimension is ValidationDimension.EMPLOYEE_MATCH]
    assert len(emp_issues) == 1
    assert emp_issues[0].code == "unmatched_employee_no"
    assert emp_issues[0].affected_count == 3
    assert set(emp_issues[0].sample_keys) == {"", "   ", " E001 "}
    assert "空白工号" in emp_issues[0].message
    assert "含首尾空白" in emp_issues[0].message
