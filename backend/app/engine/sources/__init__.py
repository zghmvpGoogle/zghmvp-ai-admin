"""沙箱 DuckDB 数据提取、四维输入校验与 SHA-256 Parquet 快照归档。"""

from app.engine.sources.duckdb_source import (
    FETCH_MONTH_PARAM_NAME,
    FETCH_MONTH_PLACEHOLDER,
    MAX_FETCH_PREVIEW_LIMIT,
    MAX_FETCH_SQL_LENGTH,
    FetchPreviewColumn,
    FetchPreviewExecutionResult,
    execute_readonly_fetch_full,
    execute_readonly_fetch_preview,
    extract_and_aggregate,
    open_sandboxed_duckdb,
    validate_readonly_fetch_sql,
)
from app.engine.sources.snapshot import (
    SnapshotArchiveResult,
    SnapshotIntegrityError,
    compute_file_sha256,
    verify_and_scan_parquet,
    write_parquet_snapshot,
)
from app.engine.sources.validator import (
    InputValidationIssue,
    InputValidationReport,
    MonthlyBaselineSummary,
    ValidationDimension,
    build_baseline_summary,
    validate_assessment_input,
)

__all__ = [
    "FETCH_MONTH_PARAM_NAME",
    "FETCH_MONTH_PLACEHOLDER",
    "MAX_FETCH_PREVIEW_LIMIT",
    "MAX_FETCH_SQL_LENGTH",
    "FetchPreviewColumn",
    "FetchPreviewExecutionResult",
    "InputValidationIssue",
    "InputValidationReport",
    "MonthlyBaselineSummary",
    "SnapshotArchiveResult",
    "SnapshotIntegrityError",
    "ValidationDimension",
    "build_baseline_summary",
    "compute_file_sha256",
    "execute_readonly_fetch_full",
    "execute_readonly_fetch_preview",
    "extract_and_aggregate",
    "open_sandboxed_duckdb",
    "validate_assessment_input",
    "validate_readonly_fetch_sql",
    "verify_and_scan_parquet",
    "write_parquet_snapshot",
]
