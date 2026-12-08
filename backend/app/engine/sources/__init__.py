"""沙箱 DuckDB 数据提取、四维输入校验与 SHA-256 Parquet 快照归档。"""

from app.engine.sources.duckdb_source import (
    DuckDBSourceError,
    PgTableExtractSpec,
    extract_and_aggregate,
    extract_tables_from_readonly_pg,
    open_sandboxed_duckdb,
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
    "DuckDBSourceError",
    "InputValidationIssue",
    "InputValidationReport",
    "MonthlyBaselineSummary",
    "PgTableExtractSpec",
    "SnapshotArchiveResult",
    "SnapshotIntegrityError",
    "ValidationDimension",
    "build_baseline_summary",
    "compute_file_sha256",
    "extract_and_aggregate",
    "extract_tables_from_readonly_pg",
    "open_sandboxed_duckdb",
    "validate_assessment_input",
    "verify_and_scan_parquet",
    "write_parquet_snapshot",
]
