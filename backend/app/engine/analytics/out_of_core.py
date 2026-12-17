"""受控外存计算引擎（DuckDB 2.x 外存溢盘 + Polars 流式引擎）。

纯计算引擎层（遵循 R9/R10）：
- 严禁导入 fastapi、app.modules、app.auth、app.tenancy、app.db、app.tasks、app.notifications；
- 严禁调用 .map_elements()、.map_rows()、.iter_rows()；
- 临时本地表格（ExcelNode / scope_kind='local_excel'）严禁进入外存暂存区或写盘，保持既有内存零落盘红线；
- 涉人未聚合明细严禁绕过既有涉人保护汇总路径。
"""

from __future__ import annotations

import ast
import contextlib
import math
import os
import re
import shutil
import tempfile
import unicodedata  # noqa: F401  隔离前预载，供 ast.parse 解析中文标识符
from collections import defaultdict
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path
from threading import Timer
from time import monotonic
from typing import Any, Final, Literal
from uuid import UUID, uuid4

import duckdb
import polars as pl
from pydantic import BaseModel, ConfigDict, Field

from app.engine.analytics.arrow import ArrowStreamAdapter
from app.engine.analytics.combine import CombinationError
from app.engine.analytics.graph import Address, PlanGraph
from app.engine.analytics.isolation import LimitExceeded
from app.engine.analytics.nodes import (
    AggregateNode,
    ChartNode,
    DatasetNode,
    ExcelNode,
    FilterNode,
    FormulaNode,
    JoinNode,
    Node,
    OutputNode,
    RatioNode,
    Scalar,
    SelectNode,
    SortNode,
    SourceNode,
    SplitNode,
    StandardizeNode,
    UnionNode,
)
from app.engine.analytics.plan import Plan
from app.engine.analytics.processing import (
    CleanNode,
    ConvertNode,
    DeduplicateNode,
    MissingNode,
    ProcessingError,
    TrimNode,
    UniqueNode,
)
from app.engine.analytics.registry import FIELD_NAME_PATTERN, OOC_SUPPORTED_TYPE_NAMES
from app.engine.analytics.rules import (
    MAX_FUZZY_UNIQUE_VALUES,
    StandardizationStats,
    _fuzzy_lookup_frame,
)
from app.engine.analytics.sandbox import (
    COMBINED_BUSINESS_SCOPE,
    DEPARTMENT_KEY,
    ROW_DEPARTMENT,
    Limits,
    ScopeKind,
)

_SAFE_IDENT_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z_\u4e00-\u9fff][A-Za-z_0-9\u4e00-\u9fff]{0,62}$")
_FIELD_NAME_RE: Final[re.Pattern[str]] = re.compile(FIELD_NAME_PATTERN)
_SAFE_SEGMENT_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_PII_LITERAL_RE: Final[re.Pattern[str]] = re.compile(r"[0-9]{7,}|@")
_ISO_DATE_RE: Final[re.Pattern[str]] = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# 与 Polars str.strip_chars() / Rust regex \s 完全对齐的全部 25 个 Unicode White_Space 字符
_UNICODE_WHITESPACE_CHARS: Final[str] = (
    "\t\n\x0b\x0c\r \x85\xa0\u1680"
    "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u2028\u2029\u202f\u205f\u3000"
)
_RE2_SAFE_ESCAPES: Final[frozenset[str]] = frozenset(r"tnr\.^$*+?()[]{}|-/")

# 受控外存引擎支持算子清单（与 registry.OOC_SUPPORTED_TYPE_NAMES 严格同源）
OOC_SUPPORTED_NODE_TYPES: Final[tuple[type[Node], ...]] = (
    DatasetNode,
    FilterNode,
    SplitNode,
    JoinNode,
    UnionNode,
    AggregateNode,
    RatioNode,
    SelectNode,
    SortNode,
    OutputNode,
    ChartNode,
    DeduplicateNode,
    TrimNode,
    MissingNode,
    UniqueNode,
    ConvertNode,
    CleanNode,
    StandardizeNode,
    FormulaNode,
)

_SQL_CMP_OPS: Final[dict[str, str]] = {
    "eq": "=",
    "ne": "!=",
    "gt": ">",
    "ge": ">=",
    "lt": "<",
    "le": "<=",
}

_PREVIEW_SAMPLE_CAP: Final[int] = 50


class OutOfCoreError(ValueError):
    """受控外存计算引擎业务或安全约束异常。"""

    def __init__(self, code: str, message: str, *, node_id: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.node_id = node_id


class OutOfCoreConfig(BaseModel):
    """单次外存作业的内存、线程、溢盘空间与超时硬预算。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    memory_mb: int = Field(default=256, ge=16, le=4096)
    threads: int = Field(default=2, ge=1, le=8)
    max_temp_mb: int = Field(default=1024, ge=16, le=32768)
    timeout_seconds: float = Field(default=60.0, gt=0.0, le=3600.0)
    max_source_rows: int = Field(default=10_000_000, ge=1, le=50_000_000)
    max_output_rows: int = Field(default=10_000, ge=1, le=10_000_000)
    preserve_insertion_order: bool = False

    @property
    def max_temp_bytes(self) -> int:
        return self.max_temp_mb * 1024 * 1024

    @property
    def effective_duckdb_threads(self) -> int:
        # 低内存限额（如 64MiB）下限制 DuckDB 并发线程数，避免每线程基线缓冲叠加触发误报 OOM。
        return max(1, min(self.threads, max(1, self.memory_mb // 64)))

    @property
    def effective_duckdb_memory_mb(self) -> int:
        """为隔离工作进程内 DuckDB 非托管堆、Parquet 解压缓冲与运行时预留安全余量，避免未及溢盘即触发 OS RSS 看门狗。"""
        if self.memory_mb <= 64:
            return self.memory_mb
        return max(48, int(self.memory_mb * 0.60))


def _quote_ident(name: str) -> str:
    if _SAFE_IDENT_RE.fullmatch(name) is None:
        raise OutOfCoreError("invalid_identifier", f"非法的分析列名或标识符：{name!r}")
    return f'"{name}"'


def _polars_dtype_to_duckdb_type(dtype: pl.DataType) -> str:
    """将 Polars 列类型精确映射为 DuckDB SQL 类型，防止 CSV auto_detect 篡改前导零字符串等声明类型。"""
    if dtype == pl.String:
        return "VARCHAR"
    if dtype == pl.Boolean:
        return "BOOLEAN"
    if dtype == pl.Int8:
        return "TINYINT"
    if dtype == pl.Int16:
        return "SMALLINT"
    if dtype == pl.Int32:
        return "INTEGER"
    if dtype == pl.Int64:
        return "BIGINT"
    if dtype == pl.UInt8:
        return "UTINYINT"
    if dtype == pl.UInt16:
        return "USMALLINT"
    if dtype == pl.UInt32:
        return "UINTEGER"
    if dtype == pl.UInt64:
        return "UBIGINT"
    if dtype == pl.Float32:
        return "FLOAT"
    if dtype == pl.Float64:
        return "DOUBLE"
    if dtype == pl.Date:
        return "DATE"
    if isinstance(dtype, pl.Datetime):
        return "TIMESTAMPTZ" if dtype.time_zone is not None else "TIMESTAMP"
    if isinstance(dtype, pl.Decimal):
        precision = dtype.precision or 38
        scale = dtype.scale or 0
        return f"DECIMAL({precision}, {scale})"
    raise OutOfCoreError("invalid_source", f"外存引擎不支持的列类型：{dtype}")


def _sql_string_literal(value: str) -> str:
    if "\x00" in value:
        raise OutOfCoreError("invalid_literal", "筛选或路径字符串包含非法空字符")
    return "'" + value.replace("'", "''") + "'"


def _validate_safe_file_path(path: Path) -> Path:
    """校验路径存在、非符号链接且为普通文件，拒绝空字符与符号链接穿越。"""
    raw = str(path)
    if "\x00" in raw:
        raise OutOfCoreError("invalid_source", "外存输入路径包含非法字符")
    if path.is_symlink():
        raise OutOfCoreError("sandbox_violation", "禁止外存引擎读取符号链接文件")
    resolved = path.resolve(strict=True)
    if resolved.is_symlink() or not resolved.is_file():
        raise OutOfCoreError("invalid_source", "外存输入路径必须是普通文件")
    return resolved


def _dir_bytes(path: Path) -> int:
    if not path.exists():
        return 0
    total = 0
    for dirpath, _dirnames, filenames in os.walk(path, followlinks=False):
        cur = Path(dirpath)
        for fname in filenames:
            fp = cur / fname
            with contextlib.suppress(OSError):
                if not fp.is_symlink():
                    total += fp.stat().st_size
    return total


@dataclass(frozen=True)
class StagedSource:
    """经父进程授权、范围裁剪与完整性校验后交付给外存引擎的持久数据源。"""

    source_id: UUID
    name: str
    format: Literal["parquet", "csv"]
    paths: tuple[Path, ...]
    schema: dict[str, pl.DataType]
    measures: frozenset[str]
    dimensions: tuple[str, ...]
    scope_kind: ScopeKind
    department_domain: UUID | None = None
    department_identity: str | None = ROW_DEPARTMENT
    authorized_departments: frozenset[str] | None = None
    combine_allowed: bool = True
    cross_source_combine: bool = False
    code_allowed: bool = True
    restricted: bool = False
    person_key: str | None = None
    row_count: int | None = None

    def __post_init__(self) -> None:
        if self.scope_kind == "local_excel":
            raise OutOfCoreError("local_excel_forbidden", "临时上传本地表格严禁落盘或进入外存暂存区")
        if self.person_key is not None:
            raise OutOfCoreError("person_source_unsupported", "涉人数据必须走既有涉人保护汇总路径，禁止进入明文外存表")
        if not self.paths:
            raise OutOfCoreError("invalid_source", "外存数据源缺少可读输入文件")
        resolved_paths = tuple(_validate_safe_file_path(p) for p in self.paths)
        object.__setattr__(self, "paths", resolved_paths)
        normalized_schema = dict(pl.Schema(self.schema))
        object.__setattr__(self, "schema", normalized_schema)
        for col in normalized_schema:
            _quote_ident(col)


class OutOfCoreWorkspace:
    """单次作业独占的外存临时目录与受控 DuckDB/Polars 会话管理器，退出时确定性归零清理。"""

    def __init__(
        self,
        config: OutOfCoreConfig,
        *,
        base_dir: Path | None = None,
        job_id: str | None = None,
    ) -> None:
        self.config = config
        self._base_dir = base_dir
        raw_job = (job_id or uuid4().hex[:12]).strip()
        self.job_id = raw_job if _SAFE_SEGMENT_RE.fullmatch(raw_job) else uuid4().hex[:12]
        self._root: Path | None = None
        self._owned = True
        self._closed = False
        self.peak_disk_bytes = 0
        self.peak_spill_bytes = 0

    @classmethod
    def attach(cls, root: Path, config: OutOfCoreConfig) -> OutOfCoreWorkspace:
        """在隔离工作进程中挂载父进程已创建的独占作业目录（子进程不销毁根目录，由父进程统一清理）。"""
        if root.is_symlink():
            raise OutOfCoreError("sandbox_violation", "外存工作目录禁止为符号链接")
        resolved = root.resolve(strict=True)
        if resolved.is_symlink() or not resolved.is_dir():
            raise OutOfCoreError("sandbox_violation", "外存工作目录无效")
        for sub_name in ("inputs", "spill", "outputs"):
            sub = resolved / sub_name
            if sub.is_symlink() or not sub.is_dir():
                raise OutOfCoreError("sandbox_violation", f"外存工作子目录缺失或非法：{sub_name}")
        ws = cls(config, job_id="attached")
        ws._root = resolved
        ws._owned = False
        ws._closed = False
        return ws

    @property
    def is_closed(self) -> bool:
        return self._closed or self._root is None

    def __enter__(self) -> OutOfCoreWorkspace:
        parent = str(self._base_dir.resolve()) if self._base_dir is not None else None
        created = Path(tempfile.mkdtemp(prefix=f"zghmvp-ooc-{self.job_id}-", dir=parent)).resolve()
        os.chmod(created, 0o700)
        self._root = created
        (created / "inputs").mkdir(mode=0o700, exist_ok=True)
        (created / "spill").mkdir(mode=0o700, exist_ok=True)
        (created / "outputs").mkdir(mode=0o700, exist_ok=True)
        return self

    def __exit__(self, *_: object) -> None:
        self.cleanup()

    @property
    def root(self) -> Path:
        if self._root is None or self._closed:
            raise OutOfCoreError("workspace_closed", "外存工作空间尚未打开或已销毁")
        return self._root

    @property
    def inputs_dir(self) -> Path:
        return self.root / "inputs"

    @property
    def spill_dir(self) -> Path:
        return self.root / "spill"

    @property
    def outputs_dir(self) -> Path:
        return self.root / "outputs"

    def reject_local_excel(self, *, scope_kind: str | None = None, node: Node | None = None) -> None:
        """临时上传本地表格零落盘硬拦截。"""
        if scope_kind == "local_excel" or isinstance(node, ExcelNode):
            raise OutOfCoreError("local_excel_forbidden", "临时上传本地表格严禁落盘或进入外存暂存区")

    def allocate_input_dir(self, source_key: str) -> Path:
        if _SAFE_SEGMENT_RE.fullmatch(source_key) is None:
            raise OutOfCoreError("invalid_source", f"非法的外存输入目录标识：{source_key!r}")
        target = (self.inputs_dir / source_key).resolve()
        if not target.is_relative_to(self.inputs_dir):
            raise OutOfCoreError("sandbox_violation", "外存输入路径越出作业目录")
        target.mkdir(mode=0o700, parents=True, exist_ok=True)
        return target

    def allocate_output_parquet(self, tag: str) -> Path:
        safe_tag = re.sub(r"[^A-Za-z0-9_-]", "_", tag)[:48] or "step"
        target = (self.outputs_dir / f"{safe_tag}_{uuid4().hex[:8]}.parquet").resolve()
        if not target.is_relative_to(self.outputs_dir):
            raise OutOfCoreError("sandbox_violation", "外存输出路径越出作业目录")
        return target

    def measure_spill_bytes(self) -> int:
        if self._root is None or self._closed:
            return 0
        current = _dir_bytes(self._root / "spill")
        if current > self.peak_spill_bytes:
            self.peak_spill_bytes = current
        return current

    def measure_disk_bytes(self) -> int:
        if self._root is None or self._closed:
            return 0
        current = _dir_bytes(self._root)
        if current > self.peak_disk_bytes:
            self.peak_disk_bytes = current
        return current

    def assert_disk_budget(self) -> int:
        self.measure_spill_bytes()
        used = self.measure_disk_bytes()
        if used > self.config.max_temp_bytes:
            raise LimitExceeded("分析外存临时目录超过容量上限")
        return used

    @contextmanager
    def open_duckdb(
        self,
        *,
        allowed_files: Sequence[Path] = (),
    ) -> Generator[duckdb.DuckDBPyConnection]:
        """打开并锁定受控 DuckDB 2.x 外存会话：仅开放作业目录与显式授权单文件，禁用外网、扩展与配置篡改。"""
        root_str = self.root.as_posix()
        spill_str = self.spill_dir.as_posix()
        verified_files: list[str] = []
        seen_files: set[str] = set()
        for raw_file in allowed_files:
            resolved = _validate_safe_file_path(raw_file)
            posix = resolved.as_posix()
            if posix not in seen_files:
                seen_files.add(posix)
                verified_files.append(posix)

        eff_threads = self.config.effective_duckdb_threads
        eff_mem_mb = self.config.effective_duckdb_memory_mb
        con = duckdb.connect(":memory:")
        try:
            con.execute("SET enable_progress_bar = false")
            con.execute(f"SET threads = {eff_threads}")
            con.execute(f"SET async_threads = {eff_threads}")
            con.execute(f"SET memory_limit = '{eff_mem_mb}MiB'")
            con.execute(f"SET temp_directory = {_sql_string_literal(spill_str)}")
            con.execute(f"SET max_temp_directory_size = '{self.config.max_temp_mb}MiB'")
            con.execute(f"SET preserve_insertion_order = {'true' if self.config.preserve_insertion_order else 'false'}")
            con.execute("SET allow_community_extensions = false")
            con.execute("SET autoinstall_known_extensions = false")
            con.execute("SET autoload_known_extensions = false")
            con.execute(f"SET allowed_directories = [{_sql_string_literal(root_str)}]")
            if verified_files:
                allowed_list = ", ".join(_sql_string_literal(p) for p in verified_files)
                con.execute(f"SET allowed_paths = [{allowed_list}]")
            con.execute("SET enable_external_access = false")
            con.execute("SET lock_configuration = true")
            yield con
        finally:
            with contextlib.suppress(Exception):
                con.close()
            self.measure_spill_bytes()
            self.measure_disk_bytes()

    @contextmanager
    def polars_streaming_env(self) -> Generator[None]:
        """在当前作用域配置 Polars 流式引擎外存预算与独占溢盘目录，退出时恢复原环境变量。"""
        updates = {
            "POLARS_OOC_MEMORY_BUDGET_MB": str(self.config.memory_mb),
            "POLARS_OOC_SPILL_DIR": self.spill_dir.as_posix(),
            "POLARS_OOC_DISK_BUDGET_MB": str(self.config.max_temp_mb),
            "POLARS_MAX_THREADS": str(self.config.threads),
        }
        previous = {key: os.environ.get(key) for key in updates}
        try:
            os.environ.update(updates)
            pl.Config.reload_env_vars()
            yield
        finally:
            for key, old_val in previous.items():
                if old_val is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = old_val
            pl.Config.reload_env_vars()
            self.measure_spill_bytes()
            self.measure_disk_bytes()

    def cleanup(self) -> None:
        root = self._root
        self._closed = True
        if root is None:
            return
        self._root = None
        if self._owned and root.exists():
            shutil.rmtree(root, ignore_errors=False)


def scan_staged_source_lazy(source: StagedSource) -> pl.LazyFrame:
    """对已验证的持久数据源构建 Polars 惰性扫描计划（Parquet / CSV），避免读取阶段整表物化。"""
    if source.scope_kind == "local_excel":
        raise OutOfCoreError("local_excel_forbidden", "临时上传本地表格严禁进入外存惰性扫描路径")
    cols = list(source.schema)
    schema = pl.Schema(source.schema)
    if source.format == "parquet":
        scans = [pl.scan_parquet(p).select(cols).cast(schema) for p in source.paths]
    else:
        scans = [pl.scan_csv(p, schema_overrides=source.schema).select(cols).cast(schema) for p in source.paths]
    return pl.concat(scans, how="vertical") if len(scans) > 1 else scans[0]


@dataclass(frozen=True)
class _PortMeta:
    """外存执行期间各端口的逻辑视图与模式元信息（不持有全量数据行）。"""

    view_name: str
    schema: dict[str, pl.DataType]
    measures: frozenset[str]
    dimensions: tuple[str, ...]
    grouped: bool
    scope_kind: ScopeKind
    department_domain: UUID | None
    department_identity: str | None
    authorized_departments: frozenset[str] | None
    combine_allowed: bool
    cross_source_combine: bool
    code_allowed: bool
    restricted: bool
    parquet_path: Path | None = None
    notes: tuple[str, ...] = ()

    @property
    def public_columns(self) -> list[str]:
        return [c for c in self.schema if c != ROW_DEPARTMENT]


@dataclass(frozen=True)
class OutOfCorePortOutput:
    """外存计算单个输出端口的结果快照（汇总端口全量返回，非受限明细按样本上限截取，受限明细仅返零行结构）。"""

    frame: pl.DataFrame
    grouped: bool
    row_count: int
    dimensions: tuple[str, ...]
    measures: frozenset[str]
    parquet_path: Path | None = None
    restricted: bool = False
    schema_only: bool = False
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class OutOfCorePlanResult:
    """单次外存 DAG 执行结果及资源使用摘要。"""

    outputs: dict[Address, OutOfCorePortOutput]
    peak_spill_bytes: int
    peak_disk_bytes: int


def _is_float_dtype(dtype: pl.DataType) -> bool:
    return dtype in (pl.Float32, pl.Float64)


def _is_numeric_dtype(dtype: pl.DataType) -> bool:
    return dtype.is_numeric()


def _sql_filter_predicate(
    column: str,
    dtype: pl.DataType,
    op: str,
    value: Scalar,
    *,
    scope_kind: ScopeKind,
    is_literal: bool,
) -> str:
    """构造与 plan.py 100% 语义等价（含类型边界、安全约束、NULL 与 NaN 处理）的 DuckDB WHERE 谓词。"""
    if op not in _SQL_CMP_OPS:
        raise ValueError("不支持的筛选运算符")
    col_sql = _quote_ident(column)
    sql_op = _SQL_CMP_OPS[op]

    if isinstance(value, bool):
        if dtype != pl.Boolean or op not in {"eq", "ne"}:
            raise ValueError("筛选值与列类型不匹配")
        rhs = "TRUE" if value else "FALSE"
        return f"COALESCE(({col_sql} {sql_op} {rhs}), FALSE)"

    if isinstance(value, int | float):
        if not math.isfinite(float(value)):
            raise ValueError("筛选值无效")
        if is_literal and abs(value) >= 1_000_000_000:
            raise ValueError("长数字条件须使用运行时参数")
        if not _is_numeric_dtype(dtype):
            raise ValueError("筛选值与列类型不匹配")
        rhs = repr(float(value)) if isinstance(value, float) else str(value)
        if _is_float_dtype(dtype):
            # Polars 对 NaN 比较：eq/gt/ge/lt/le 为 False，ne 为 True；与 DuckDB 默认 NaN 序对齐。
            if op == "ne":
                return f"COALESCE((isnan({col_sql}) OR {col_sql} != {rhs}), FALSE)"
            return f"COALESCE((NOT isnan({col_sql}) AND {col_sql} {sql_op} {rhs}), FALSE)"
        return f"COALESCE(({col_sql} {sql_op} {rhs}), FALSE)"

    if isinstance(value, str):
        if is_literal:
            if scope_kind == "department_domain":
                raise ValueError("文本条件须使用运行时参数")
            if not value or len(value) > 128 or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
                raise ValueError("文本筛选值无效")
            if _PII_LITERAL_RE.search(value):
                raise ValueError("文本筛选值不得包含个人信息常量")
        if dtype == pl.String:
            return f"COALESCE(({col_sql} {sql_op} {_sql_string_literal(value)}), FALSE)"
        if dtype == pl.Date or isinstance(dtype, pl.Datetime):
            if _ISO_DATE_RE.fullmatch(value) is None:
                raise ValueError("筛选值与列类型不匹配")
            try:
                date.fromisoformat(value)
            except ValueError as exc:
                raise ValueError("筛选值与列类型不匹配") from exc
            lhs = f"CAST({col_sql} AS DATE)" if isinstance(dtype, pl.Datetime) else col_sql
            return f"COALESCE(({lhs} {sql_op} DATE {_sql_string_literal(value)}), FALSE)"
        raise ValueError("筛选值与列类型不匹配")

    raise ValueError("筛选值类型不支持")


def _sql_filter_in_predicate(
    column: str,
    dtype: pl.DataType,
    op: str,
    values: Sequence[Scalar],
    *,
    scope_kind: ScopeKind,
) -> str:
    """构造与 plan.py 100% 语义等价的多选（in / not_in）DuckDB WHERE 谓词。"""
    if op not in {"in", "not_in"} or not values:
        raise ValueError("不支持的筛选运算符")
    col_sql = _quote_ident(column)
    lhs = col_sql
    sql_literals: list[str] = []
    for val in values:
        if isinstance(val, bool):
            if dtype != pl.Boolean:
                raise ValueError("筛选值与列类型不匹配")
            sql_literals.append("TRUE" if val else "FALSE")
        elif isinstance(val, int | float):
            if not math.isfinite(float(val)):
                raise ValueError("筛选值无效")
            if abs(val) >= 1_000_000_000:
                raise ValueError("长数字条件须使用运行时参数")
            if not _is_numeric_dtype(dtype):
                raise ValueError("筛选值与列类型不匹配")
            sql_literals.append(repr(float(val)) if isinstance(val, float) else str(val))
        elif isinstance(val, str):
            if scope_kind == "department_domain":
                raise ValueError("文本条件须使用运行时参数")
            if not val or len(val) > 128 or any(ord(ch) < 32 or ord(ch) == 127 for ch in val):
                raise ValueError("文本筛选值无效")
            if _PII_LITERAL_RE.search(val):
                raise ValueError("文本筛选值不得包含个人信息常量")
            if dtype == pl.String:
                sql_literals.append(_sql_string_literal(val))
            elif dtype == pl.Date or isinstance(dtype, pl.Datetime):
                if _ISO_DATE_RE.fullmatch(val) is None:
                    raise ValueError("筛选值与列类型不匹配")
                try:
                    date.fromisoformat(val)
                except ValueError as exc:
                    raise ValueError("筛选值与列类型不匹配") from exc
                if isinstance(dtype, pl.Datetime):
                    lhs = f"CAST({col_sql} AS DATE)"
                sql_literals.append(f"DATE {_sql_string_literal(val)}")
            else:
                raise ValueError("筛选值与列类型不匹配")
        else:
            raise ValueError("筛选值类型不支持")
    in_list = ", ".join(sql_literals)
    if _is_float_dtype(dtype):
        if op == "in":
            return f"COALESCE(({lhs} IS NOT NULL AND NOT isnan({lhs}) AND {lhs} IN ({in_list})), FALSE)"
        return f"COALESCE(({lhs} IS NOT NULL AND (isnan({lhs}) OR {lhs} NOT IN ({in_list}))), FALSE)"
    if op == "in":
        return f"COALESCE(({lhs} IS NOT NULL AND {lhs} IN ({in_list})), FALSE)"
    return f"COALESCE(({lhs} IS NOT NULL AND {lhs} NOT IN ({in_list})), FALSE)"


def _parquet_row_group_size(ws: OutOfCoreWorkspace) -> int:
    # 低内存预算下缩小 Parquet 行组缓冲，避免写出阶段额外占用过多工作内存。
    return 16_384 if ws.config.memory_mb <= 128 else 65_536


def _materialize_view_to_parquet(
    con: duckdb.DuckDBPyConnection,
    ws: OutOfCoreWorkspace,
    *,
    sql: str,
    view_name: str,
    tag: str,
) -> tuple[Path, dict[str, pl.DataType]]:
    """将重算子或扇出中间结果物化至作业独占 outputs/ 目录 Parquet，并绑定只读视图供下游复用。"""
    out_path = ws.allocate_output_parquet(tag)
    rg_size = _parquet_row_group_size(ws)
    con.execute(
        f"COPY ({sql}) TO {_sql_string_literal(out_path.as_posix())} (FORMAT PARQUET, ROW_GROUP_SIZE {rg_size})"
    )
    ws.assert_disk_budget()
    con.execute(
        f"CREATE OR REPLACE TEMP VIEW {_quote_ident(view_name)} AS "
        f"SELECT * FROM read_parquet({_sql_string_literal(out_path.as_posix())})"
    )
    schema = dict(pl.scan_parquet(out_path).collect_schema())
    return out_path, schema


def _create_temp_view(
    con: duckdb.DuckDBPyConnection,
    *,
    sql: str,
    view_name: str,
) -> dict[str, pl.DataType]:
    con.execute(f"CREATE OR REPLACE TEMP VIEW {_quote_ident(view_name)} AS {sql}")
    empty_df = pl.DataFrame(con.sql(f"SELECT * FROM {_quote_ident(view_name)} LIMIT 0"))
    return dict(empty_df.schema)


def _fetch_one(con: duckdb.DuckDBPyConnection, sql: str) -> tuple[Any, ...] | None:
    """在 DuckDB 2.x 中一次性拉完单行查询结果以立即释放连接结果句柄，避免 ResourceInUseException。"""
    rows = con.execute(sql).fetchall()
    return rows[0] if rows else None


def _check_missing_keys(
    con: duckdb.DuckDBPyConnection,
    view_name: str,
    schema: Mapping[str, pl.DataType],
    keys: Sequence[str],
    *,
    node_id: str,
) -> None:
    clauses: list[str] = []
    for k in keys:
        q = _quote_ident(k)
        if _is_float_dtype(schema[k]):
            clauses.append(f"({q} IS NULL OR isnan({q}))")
        else:
            clauses.append(f"({q} IS NULL)")
    row = _fetch_one(con, f"SELECT 1 FROM {_quote_ident(view_name)} WHERE {' OR '.join(clauses)} LIMIT 1")
    if row is not None:
        raise ProcessingError("missing_key", "keys", node_id=node_id)


def _join_right_names(left: _PortMeta, right: _PortMeta, rk: str | Sequence[str], *, node_id: str) -> dict[str, str]:
    excluded = {rk} if isinstance(rk, str) else set(rk)
    extras = [c for c in right.schema if c not in excluded and (c in right.dimensions or c in right.measures)]
    names = {c: f"right_{c}" if c in left.schema else c for c in extras}
    if (
        len(set(names.values())) != len(names)
        or set(names.values()).intersection(left.schema)
        or any(len(c) > 63 for c in names.values())
        or len(left.dimensions) + len(left.measures) + len(names) > 64
    ):
        raise CombinationError("join_columns", node_id=node_id)
    return names


def _estimate_join_rows_duckdb(
    con: duckdb.DuckDBPyConnection,
    *,
    left_view: str,
    right_view: str,
    left_keys: Sequence[str],
    right_keys: Sequence[str],
    how: Literal["inner", "left", "right", "full"],
) -> int:
    l_valid = " AND ".join(f"{_quote_ident(k)} IS NOT NULL" for k in left_keys)
    r_valid = " AND ".join(f"{_quote_ident(k)} IS NOT NULL" for k in right_keys)
    l_nulls_row = _fetch_one(con, f"SELECT count(*) FROM {_quote_ident(left_view)} WHERE NOT ({l_valid})")
    r_nulls_row = _fetch_one(con, f"SELECT count(*) FROM {_quote_ident(right_view)} WHERE NOT ({r_valid})")
    l_nulls = int(l_nulls_row[0]) if l_nulls_row is not None else 0
    r_nulls = int(r_nulls_row[0]) if r_nulls_row is not None else 0

    norm_cols = [f"__jk_{idx}__" for idx in range(len(left_keys))]
    l_sel = ", ".join(f"{_quote_ident(k)} AS {_quote_ident(nk)}" for k, nk in zip(left_keys, norm_cols, strict=True))
    r_sel = ", ".join(f"{_quote_ident(k)} AS {_quote_ident(nk)}" for k, nk in zip(right_keys, norm_cols, strict=True))
    grp = ", ".join(_quote_ident(nk) for nk in norm_cols)
    on_clause = " AND ".join(f"lc.{_quote_ident(nk)} = rc.{_quote_ident(nk)}" for nk in norm_cols)

    stats = _fetch_one(
        con,
        f"""
        WITH lc AS (
            SELECT {l_sel}, count(*)::DOUBLE AS lcnt
            FROM {_quote_ident(left_view)}
            WHERE {l_valid}
            GROUP BY {grp}
        ),
        rc AS (
            SELECT {r_sel}, count(*)::DOUBLE AS rcnt
            FROM {_quote_ident(right_view)}
            WHERE {r_valid}
            GROUP BY {grp}
        )
        SELECT
            COALESCE(SUM(COALESCE(lc.lcnt, 0.0) * COALESCE(rc.rcnt, 0.0)), 0.0),
            COALESCE(SUM(CASE WHEN rc.rcnt IS NULL THEN lc.lcnt ELSE 0.0 END), 0.0),
            COALESCE(SUM(CASE WHEN lc.lcnt IS NULL THEN rc.rcnt ELSE 0.0 END), 0.0)
        FROM lc FULL OUTER JOIN rc ON {on_clause}
        """,
    )
    matched = float(stats[0]) if stats is not None else 0.0
    unmatched_l = float(stats[1]) if stats is not None else 0.0
    unmatched_r = float(stats[2]) if stats is not None else 0.0
    if how == "inner":
        return int(matched)
    if how == "left":
        return int(matched + unmatched_l) + l_nulls
    if how == "right":
        return int(matched + unmatched_r) + r_nulls
    return int(matched + unmatched_l + unmatched_r) + l_nulls + r_nulls


def _restrict_dept_view(
    con: duckdb.DuckDBPyConnection,
    meta: _PortMeta,
    common: frozenset[str],
    *,
    tag: str,
    node_id: str,
) -> _PortMeta:
    if meta.department_identity != ROW_DEPARTMENT or meta.schema.get(ROW_DEPARTMENT) != pl.String:
        raise CombinationError("missing_department", node_id=node_id)
    null_row = _fetch_one(
        con,
        f"SELECT 1 FROM {_quote_ident(meta.view_name)} WHERE {_quote_ident(ROW_DEPARTMENT)} IS NULL LIMIT 1",
    )
    if null_row is not None:
        raise CombinationError("missing_department", node_id=node_id)
    if not common:
        where_sql = "FALSE"
    else:
        allowed_sql = ", ".join(_sql_string_literal(d) for d in sorted(common))
        where_sql = f"{_quote_ident(ROW_DEPARTMENT)} IN ({allowed_sql})"
    restricted_view = f"v_res_{tag}"
    con.execute(
        f"CREATE OR REPLACE TEMP VIEW {_quote_ident(restricted_view)} AS "
        f"SELECT * FROM {_quote_ident(meta.view_name)} WHERE {where_sql}"
    )
    return replace(meta, view_name=restricted_view, authorized_departments=common)


def _execute_combine_ooc(
    con: duckdb.DuckDBPyConnection,
    ws: OutOfCoreWorkspace,
    node: JoinNode | UnionNode,
    inputs: list[_PortMeta],
    *,
    max_source_rows: int,
    max_output_rows: int,
    view_name: str,
    materialize: bool,
) -> _PortMeta:
    all_dept = all(m.scope_kind == "department_domain" for m in inputs)
    combine_allowed = all(m.combine_allowed for m in inputs)
    cross_source_combine = all(m.cross_source_combine for m in inputs)
    code_allowed = all(m.code_allowed for m in inputs)
    restricted = any(m.restricted for m in inputs)

    if isinstance(node, JoinNode) and node.config.match_mode != "exact":
        raise OutOfCoreError(
            "unsupported_join_mode",
            "模糊关联与时间区间（As-Of）关联仅支持内存模式执行，禁止按精确等值外存路径执行",
            node_id=node.id,
        )
    if isinstance(node, JoinNode) and node.config.allow_many_to_many and not combine_allowed:
        raise CombinationError("combine_forbidden", node_id=node.id)

    if all_dept:
        scopes = [m.authorized_departments for m in inputs if m.authorized_departments is not None]
        if (
            not scopes
            or len(scopes) != len(inputs)
            or any(m.department_domain != inputs[0].department_domain for m in inputs)
        ):
            raise CombinationError("missing_department", node_id=node.id)
        common = frozenset.intersection(*scopes)
        if isinstance(node, JoinNode):
            right_raw = inputs[1]
            r_keys = [rk for _, rk in node.config.resolved_key_pairs()]
            if ROW_DEPARTMENT not in right_raw.schema:
                raise CombinationError("missing_department", node_id=node.id)
            right_public = set(right_raw.dimensions) | right_raw.measures
            if any(k not in right_public for k in r_keys):
                raise CombinationError("join_key", "right_key", node_id=node.id)
            if not node.config.allow_many_to_many:
                null_pred = " OR ".join(f"{_quote_ident(k)} IS NULL" for k in r_keys)
                null_rk = _fetch_one(
                    con,
                    f"SELECT 1 FROM {_quote_ident(right_raw.view_name)} WHERE {null_pred} LIMIT 1",
                )
                grp_cols = ", ".join(_quote_ident(k) for k in (ROW_DEPARTMENT, *r_keys))
                dup_rk = _fetch_one(
                    con,
                    f"SELECT 1 FROM {_quote_ident(right_raw.view_name)} "
                    f"GROUP BY {grp_cols} HAVING count(*) > 1 LIMIT 1",
                )
                if null_rk is not None or dup_rk is not None:
                    raise CombinationError("duplicate_right_key", "right_key", node_id=node.id)
        restricted_inputs = [
            _restrict_dept_view(con, m, common, tag=f"{node.id}_{i}", node_id=node.id) for i, m in enumerate(inputs)
        ]
        left = restricted_inputs[0]
        if isinstance(node, UnionNode):
            return _execute_union_ooc(
                con,
                ws,
                node,
                restricted_inputs,
                max_source_rows=max_source_rows,
                view_name=view_name,
                materialize=materialize,
                business_combined=False,
                target_domain=left.department_domain,
                target_scope=common,
                scope_kind="department_domain",
                combine_allowed=combine_allowed,
                cross_source_combine=cross_source_combine,
                code_allowed=code_allowed,
                restricted=restricted,
            )
        return _execute_join_ooc(
            con,
            ws,
            node,
            left,
            restricted_inputs[1],
            max_source_rows=max_source_rows,
            max_output_rows=max_output_rows,
            view_name=view_name,
            materialize=True,
            use_dept_key=True,
            target_domain=left.department_domain,
            target_scope=common,
            scope_kind="department_domain",
            combine_allowed=combine_allowed,
            cross_source_combine=cross_source_combine,
            code_allowed=code_allowed,
            restricted=restricted,
        )

    # 业务范围 / 跨来源非涉人组合
    if any(
        m.department_identity != ROW_DEPARTMENT
        or ROW_DEPARTMENT not in m.schema
        or m.authorized_departments is None
        or (m.scope_kind == "department_domain" and not m.cross_source_combine)
        for m in inputs
    ):
        raise CombinationError("missing_department", node_id=node.id)
    tenant_domains = {m.department_domain for m in inputs}
    if None in tenant_domains or len(tenant_domains) > 1:
        raise CombinationError("missing_department", node_id=node.id)
    target_domain = next(iter(tenant_domains))
    target_scope = frozenset({COMBINED_BUSINESS_SCOPE})

    if isinstance(node, UnionNode):
        return _execute_union_ooc(
            con,
            ws,
            node,
            inputs,
            max_source_rows=max_source_rows,
            view_name=view_name,
            materialize=materialize,
            business_combined=True,
            target_domain=target_domain,
            target_scope=target_scope,
            scope_kind="business_scope",
            combine_allowed=combine_allowed,
            cross_source_combine=cross_source_combine,
            code_allowed=code_allowed,
            restricted=restricted,
        )
    return _execute_join_ooc(
        con,
        ws,
        node,
        inputs[0],
        inputs[1],
        max_source_rows=max_source_rows,
        max_output_rows=max_output_rows,
        view_name=view_name,
        materialize=True,
        use_dept_key=False,
        target_domain=target_domain,
        target_scope=target_scope,
        scope_kind="business_scope",
        combine_allowed=combine_allowed,
        cross_source_combine=cross_source_combine,
        code_allowed=code_allowed,
        restricted=restricted,
    )


def _execute_union_ooc(
    con: duckdb.DuckDBPyConnection,
    ws: OutOfCoreWorkspace,
    node: UnionNode,
    inputs: list[_PortMeta],
    *,
    max_source_rows: int,
    view_name: str,
    materialize: bool,
    business_combined: bool,
    target_domain: UUID | None,
    target_scope: frozenset[str],
    scope_kind: ScopeKind,
    combine_allowed: bool,
    cross_source_combine: bool,
    code_allowed: bool,
    restricted: bool,
) -> _PortMeta:
    left = inputs[0]
    columns = left.public_columns
    expected_types = {c: left.schema[c] for c in columns}
    total_rows = 0
    for inp in inputs:
        if set(inp.public_columns) != set(columns):
            raise CombinationError("union_schema", node_id=node.id)
        if any(inp.schema[c] != expected_types[c] for c in columns):
            raise CombinationError("union_schema", node_id=node.id)
        cnt_row = _fetch_one(con, f"SELECT count(*) FROM {_quote_ident(inp.view_name)}")
        total_rows += int(cnt_row[0]) if cnt_row is not None else 0
        if total_rows > max_source_rows:
            raise CombinationError("union_limit", node_id=node.id)

    cols_sql = ", ".join(_quote_ident(c) for c in columns)
    dept_expr = (
        f"CAST({_sql_string_literal(COMBINED_BUSINESS_SCOPE)} AS VARCHAR) AS {_quote_ident(ROW_DEPARTMENT)}"
        if business_combined
        else _quote_ident(ROW_DEPARTMENT)
    )
    select_parts = [f"SELECT {cols_sql}, {dept_expr} FROM {_quote_ident(inp.view_name)}" for inp in inputs]
    sql = " UNION ALL ".join(select_parts)

    pq_path: Path | None = None
    if materialize:
        pq_path, out_schema = _materialize_view_to_parquet(con, ws, sql=sql, view_name=view_name, tag=node.id)
    else:
        out_schema = _create_temp_view(con, sql=sql, view_name=view_name)

    return _PortMeta(
        view_name=view_name,
        schema=out_schema,
        measures=left.measures,
        dimensions=left.dimensions,
        grouped=False,
        scope_kind=scope_kind,
        department_domain=target_domain,
        department_identity=ROW_DEPARTMENT,
        authorized_departments=target_scope,
        combine_allowed=combine_allowed,
        cross_source_combine=cross_source_combine,
        code_allowed=code_allowed,
        restricted=restricted,
        parquet_path=pq_path,
    )


def _execute_join_ooc(
    con: duckdb.DuckDBPyConnection,
    ws: OutOfCoreWorkspace,
    node: JoinNode,
    left: _PortMeta,
    right: _PortMeta,
    *,
    max_source_rows: int,
    max_output_rows: int,
    view_name: str,
    materialize: bool,
    use_dept_key: bool,
    target_domain: UUID | None,
    target_scope: frozenset[str],
    scope_kind: ScopeKind,
    combine_allowed: bool,
    cross_source_combine: bool,
    code_allowed: bool,
    restricted: bool,
) -> _PortMeta:
    if node.config.match_mode != "exact":
        raise OutOfCoreError(
            "unsupported_join_mode",
            "模糊关联与时间区间（As-Of）关联仅支持内存模式执行，禁止按精确等值外存路径执行",
            node_id=node.id,
        )
    pairs = node.config.resolved_key_pairs()
    l_keys_raw = [lk for lk, _ in pairs]
    r_keys_raw = [rk for _, rk in pairs]
    left_pub_set = set(left.dimensions) | left.measures
    right_pub_set = set(right.dimensions) | right.measures
    for lk, rk in pairs:
        if lk not in left_pub_set:
            raise CombinationError("join_key", "left_key", node_id=node.id)
        if rk not in right_pub_set:
            raise CombinationError("join_key", "right_key", node_id=node.id)
        if left.schema[lk] != right.schema[rk]:
            raise CombinationError("join_type", "right_key", node_id=node.id)

    how = node.config.how
    many_to_many = node.config.allow_many_to_many
    effective_m2m_limit = min(max_output_rows, node.config.max_output_rows or max_output_rows)

    if many_to_many:
        l_keys = [ROW_DEPARTMENT, *l_keys_raw] if use_dept_key else l_keys_raw
        r_keys = [ROW_DEPARTMENT, *r_keys_raw] if use_dept_key else r_keys_raw
        estimated = _estimate_join_rows_duckdb(
            con,
            left_view=left.view_name,
            right_view=right.view_name,
            left_keys=l_keys,
            right_keys=r_keys,
            how=how,
        )
        if estimated > effective_m2m_limit:
            raise CombinationError("join_cardinality", node_id=node.id)
    elif not use_dept_key:
        # 业务范围关联默认严检右表复合键非空且唯一
        null_pred = " OR ".join(f"{_quote_ident(k)} IS NULL" for k in r_keys_raw)
        null_rk = _fetch_one(
            con,
            f"SELECT 1 FROM {_quote_ident(right.view_name)} WHERE {null_pred} LIMIT 1",
        )
        grp_cols = ", ".join(_quote_ident(k) for k in r_keys_raw)
        dup_rk = _fetch_one(
            con,
            f"SELECT 1 FROM {_quote_ident(right.view_name)} GROUP BY {grp_cols} HAVING count(*) > 1 LIMIT 1",
        )
        if null_rk is not None or dup_rk is not None:
            raise CombinationError("duplicate_right_key", "right_key", node_id=node.id)

    names = _join_right_names(left, right, r_keys_raw, node_id=node.id)
    join_kw = {"inner": "INNER JOIN", "left": "LEFT JOIN", "right": "RIGHT JOIN", "full": "FULL OUTER JOIN"}[how]
    on_parts = [f"l.{_quote_ident(lk)} = r.{_quote_ident(rk)}" for lk, rk in pairs]
    if use_dept_key:
        on_parts.insert(0, f"l.{_quote_ident(ROW_DEPARTMENT)} = r.{_quote_ident(ROW_DEPARTMENT)}")

    # 按 combine.py 精确构造左列、合并复合键列、右附加列与部门标记列
    lk_to_rk = dict(pairs)
    select_exprs: list[str] = []
    left_public = left.public_columns
    for col in left_public:
        if col in lk_to_rk:
            rk_match = lk_to_rk[col]
            if how == "right":
                select_exprs.append(f"r.{_quote_ident(rk_match)} AS {_quote_ident(col)}")
            elif how == "full":
                select_exprs.append(
                    f"COALESCE(l.{_quote_ident(col)}, r.{_quote_ident(rk_match)}) AS {_quote_ident(col)}"
                )
            else:
                select_exprs.append(f"l.{_quote_ident(col)} AS {_quote_ident(col)}")
        else:
            select_exprs.append(f"l.{_quote_ident(col)} AS {_quote_ident(col)}")
    for src_col, dst_col in names.items():
        select_exprs.append(f"r.{_quote_ident(src_col)} AS {_quote_ident(dst_col)}")
    if use_dept_key:
        if how == "right":
            select_exprs.append(f"r.{_quote_ident(ROW_DEPARTMENT)} AS {_quote_ident(ROW_DEPARTMENT)}")
        elif how == "full":
            select_exprs.append(
                f"COALESCE(l.{_quote_ident(ROW_DEPARTMENT)}, r.{_quote_ident(ROW_DEPARTMENT)}) "
                f"AS {_quote_ident(ROW_DEPARTMENT)}"
            )
        else:
            select_exprs.append(f"l.{_quote_ident(ROW_DEPARTMENT)} AS {_quote_ident(ROW_DEPARTMENT)}")
    else:
        select_exprs.append(
            f"CAST({_sql_string_literal(COMBINED_BUSINESS_SCOPE)} AS VARCHAR) AS {_quote_ident(ROW_DEPARTMENT)}"
        )

    sql = (
        f"SELECT {', '.join(select_exprs)} "
        f"FROM {_quote_ident(left.view_name)} l "
        f"{join_kw} {_quote_ident(right.view_name)} r "
        f"ON {' AND '.join(on_parts)}"
    )
    pq_path: Path | None = None
    if materialize:
        pq_path, out_schema = _materialize_view_to_parquet(con, ws, sql=sql, view_name=view_name, tag=node.id)
    else:
        out_schema = _create_temp_view(con, sql=sql, view_name=view_name)

    out_cnt_row = _fetch_one(con, f"SELECT count(*) FROM {_quote_ident(view_name)}")
    out_rows = int(out_cnt_row[0]) if out_cnt_row is not None else 0
    if many_to_many:
        if out_rows > effective_m2m_limit:
            raise CombinationError("join_cardinality", node_id=node.id)
    elif how in ("inner", "left"):
        l_cnt_row = _fetch_one(con, f"SELECT count(*) FROM {_quote_ident(left.view_name)}")
        l_rows = int(l_cnt_row[0]) if l_cnt_row is not None else 0
        if out_rows > l_rows or (how == "left" and out_rows != l_rows):
            raise CombinationError("join_cardinality", node_id=node.id)
        if node.config.max_output_rows is not None and out_rows > node.config.max_output_rows:
            raise CombinationError("join_cardinality", node_id=node.id)
    else:
        row_cap = min(max_source_rows, node.config.max_output_rows or max_source_rows)
        if out_rows > row_cap:
            raise CombinationError("join_cardinality", node_id=node.id)

    dimensions = left.dimensions + tuple(names[c] for c in right.dimensions if c in names)
    measures = left.measures.union(names[c] for c in right.measures if c in names)
    return _PortMeta(
        view_name=view_name,
        schema=out_schema,
        measures=measures,
        dimensions=dimensions,
        grouped=False,
        scope_kind=scope_kind,
        department_domain=target_domain,
        department_identity=ROW_DEPARTMENT,
        authorized_departments=target_scope,
        combine_allowed=combine_allowed,
        cross_source_combine=cross_source_combine,
        code_allowed=code_allowed,
        restricted=restricted,
        parquet_path=pq_path,
    )


def rust_regex_replacement_to_re2(replacement: str) -> str | None:
    """将 Polars Rust regex 替换模板（$1 / ${1} / $$）确定性翻译为 DuckDB RE2 替换语法（\\1）。

    若包含 RE2 不支持的命名捕获或 >=10 号捕获组，返回 None 以便外存路由安全回落内存模式。
    """
    out: list[str] = []
    i = 0
    n = len(replacement)
    while i < n:
        ch = replacement[i]
        if ch == "\\":
            out.append("\\\\")
            i += 1
            continue
        if ch == "$":
            if i + 1 >= n:
                out.append("$")
                i += 1
                continue
            nxt = replacement[i + 1]
            if nxt == "$":
                out.append("$")
                i += 2
                continue
            if nxt == "{":
                end = replacement.find("}", i + 2)
                if end == -1:
                    return None
                token = replacement[i + 2 : end]
                if len(token) == 1 and token.isdigit():
                    out.append(f"\\{token}")
                    i = end + 1
                    continue
                return None
            if nxt.isdigit():
                if i + 2 < n and (replacement[i + 2].isalnum() or replacement[i + 2] == "_"):
                    return None
                out.append(f"\\{nxt}")
                i += 2
                continue
            if nxt.isalpha() or nxt == "_":
                return None
            out.append("$")
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def is_re2_pattern_equivalent_to_rust_regex(pattern: str) -> bool:
    """判定正则表达式在 DuckDB RE2 与 Polars Rust regex 下是否保证 100% 语义等价。

    DuckDB RE2 的 \\s/\\w/\\d/\\b 与 (?i) 仅按 ASCII 处理，而 Polars Rust regex 按 Unicode 处理
    （例如 \\s 匹配全角空格 \\u3000、\\w 匹配中文字符）；因此含上述简写、Unicode 属性、POSIX 类、
    内联标志（非捕获组 (?:...) 除外）或 Rust 嵌套字符类集合运算的正则必须明确判为仅内存执行，
    防止同一份市场数据因行数跨阈值而出现不同清洗/标准化结果。
    """
    n = len(pattern)
    i = 0
    in_class = False
    class_start = False
    while i < n:
        ch = pattern[i]
        if ch == "\\":
            if i + 1 >= n:
                return False
            nxt = pattern[i + 1]
            if nxt not in _RE2_SAFE_ESCAPES:
                return False
            i += 2
            if in_class:
                class_start = False
            continue
        if in_class:
            if ch == "]" and not class_start:
                in_class = False
                i += 1
                continue
            if ch == "^" and class_start:
                i += 1
                continue
            if ch == "[":
                # 拒绝 POSIX [:...:] 与 Rust 嵌套字符类
                return False
            if i + 1 < n and pattern[i : i + 2] in {"&&", "--", "~~"}:
                return False
            class_start = False
            i += 1
            continue
        if ch == "[":
            in_class = True
            class_start = True
            i += 1
            continue
        if ch == "(" and i + 1 < n and pattern[i + 1] == "?":
            # 仅放行非捕获组 (?:...)；拒绝 (?i)/(?u)/(?m)/(?s)/(?x)/(?P<...>) 等差异构造
            if i + 2 >= n or pattern[i + 2] != ":":
                return False
            i += 3
            continue
        i += 1
    return not in_class


def is_re2_extract_equivalent_to_rust_regex(pattern: str, group_index: int) -> bool:
    """判定正则提取在 DuckDB RE2 与 Polars 下是否完全等价（含可选捕获组 NULL vs '' 边界）。"""
    if not is_re2_pattern_equivalent_to_rust_regex(pattern):
        return False
    if group_index <= 0:
        return True
    # group_index > 0 时，若正则含可选/分支/零次量词（?、*、|、{0），DuckDB 对未参与匹配的捕获组
    # 返回空串 '' 而非 Polars 的 NULL，因此此类提取明确判为仅内存执行。
    n = len(pattern)
    i = 0
    in_class = False
    class_start = False
    while i < n:
        ch = pattern[i]
        if ch == "\\":
            i += 2
            if in_class:
                class_start = False
            continue
        if in_class:
            if ch == "]" and not class_start:
                in_class = False
            elif not (ch == "^" and class_start):
                class_start = False
            i += 1
            continue
        if ch == "[":
            in_class = True
            class_start = True
            i += 1
            continue
        if ch == "(" and i + 2 < n and pattern[i + 1] == "?" and pattern[i + 2] == ":":
            i += 3
            continue
        if ch in {"?", "*", "|"}:
            return False
        if ch == "{" and i + 1 < n and pattern[i + 1] == "0":
            return False
        i += 1
    return True


def node_config_supports_out_of_core(node: Node) -> bool:
    """结合算子白名单、关联模式与 DuckDB RE2/Polars 等价正则子集检查单节点是否可安全走受控外存引擎。"""
    if isinstance(node, ExcelNode) or not isinstance(node, OOC_SUPPORTED_NODE_TYPES):
        return False
    if isinstance(node, JoinNode) and node.config.match_mode != "exact":
        return False
    if isinstance(node, CleanNode):
        if node.config.action == "regex_replace":
            return (
                node.config.pattern is not None
                and is_re2_pattern_equivalent_to_rust_regex(node.config.pattern)
                and rust_regex_replacement_to_re2(node.config.replacement) is not None
            )
        if node.config.action == "regex_extract":
            return node.config.pattern is not None and is_re2_extract_equivalent_to_rust_regex(
                node.config.pattern, node.config.group_index
            )
    if isinstance(node, StandardizeNode):
        for rule in node.config.rules:
            if rule.kind == "regex_replace" and (
                rule.pattern is None
                or not is_re2_pattern_equivalent_to_rust_regex(rule.pattern)
                or rust_regex_replacement_to_re2(rule.replacement) is None
            ):
                return False
    return True


def _unique_internal_col(existing: set[str], base: str) -> str:
    candidate = base
    idx = 0
    while candidate in existing:
        candidate = f"{base}_{idx}"
        idx += 1
    existing.add(candidate)
    return candidate


_FORMULA_BIN_SQL: Final[dict[type[ast.operator], str]] = {
    ast.Add: "+",
    ast.Sub: "-",
    ast.Mult: "*",
}
_FORMULA_CMP_SQL: Final[dict[type[ast.cmpop], str]] = {
    ast.Eq: "=",
    ast.NotEq: "!=",
    ast.Gt: ">",
    ast.GtE: ">=",
    ast.Lt: "<",
    ast.LtE: "<=",
}


def _compile_formula_sql(text: str, columns: set[str]) -> str:
    """将白名单公式 AST 编译为与 formula.py 语义及类型 100% 等价的 DuckDB SQL 表达式。"""
    if len(text) > 1024 or not re.fullmatch(r"[a-zA-Z0-9_\u4e00-\u9fff ()+*/.,<>=!\t\n-]+", text):
        raise ValueError("公式包含不支持的字符")
    try:
        root = ast.parse(re.sub(r"\bif\s*\(", "case(", text.strip()), mode="eval")
    except (SyntaxError, RecursionError, ValueError) as exc:
        raise ValueError("公式语法错误") from exc
    if sum(1 for _ in ast.walk(root)) > 96:
        raise ValueError("公式过长")

    def translate(expr_node: ast.expr, depth: int) -> str:
        if depth > 12:
            raise ValueError("公式嵌套过深")

        def sub(child: ast.expr) -> str:
            return translate(child, depth + 1)

        match expr_node:
            case ast.Name(id=key) if key in columns:
                return _quote_ident(key)
            case ast.Constant(value=value) if (
                isinstance(value, int | float)
                and not isinstance(value, bool)
                and abs(value) < 1_000_000
                and math.isfinite(value)
            ):
                return f"CAST({float(value)!r} AS DOUBLE)"
            case ast.UnaryOp(op=ast.USub(), operand=item):
                return f"(-({sub(item)}))"
            case ast.BinOp(left=a, op=ast.Div(), right=b):
                return f"(CAST({sub(a)} AS DOUBLE) / NULLIF(CAST({sub(b)} AS DOUBLE), 0.0))"
            case ast.BinOp(left=a, op=op, right=b) if type(op) in _FORMULA_BIN_SQL:
                return f"({sub(a)} {_FORMULA_BIN_SQL[type(op)]} {sub(b)})"
            case ast.Compare(left=a, ops=[cmp], comparators=[b]) if type(cmp) in _FORMULA_CMP_SQL:
                return f"({sub(a)} {_FORMULA_CMP_SQL[type(cmp)]} {sub(b)})"
            case ast.Call(func=ast.Name(id=name), args=args, keywords=[]):
                compiled_args = [sub(arg) for arg in args]
                match name, compiled_args:
                    case "case", [condition, yes, no]:
                        return f"(CASE WHEN {condition} THEN {yes} ELSE {no} END)"
                    case "coalesce", [a, b]:
                        return f"COALESCE({a}, {b})"
                    case "is_null", [a]:
                        return f"({a} IS NULL)"
                    case "upper", [a]:
                        return f"upper({a})"
                    case "lower", [a]:
                        return f"lower({a})"
                    case "length", [a]:
                        return f"CAST(length({a}) AS UINTEGER)"
                    case "year", [a]:
                        return f"CAST(extract('year' FROM {a}) AS INTEGER)"
                    case "month", [a]:
                        return f"CAST(extract('month' FROM {a}) AS TINYINT)"
        raise ValueError("公式仅支持授权列、数值和白名单函数")

    return translate(root.body, 0)


def _execute_convert_ooc(
    con: duckdb.DuckDBPyConnection,
    ws: OutOfCoreWorkspace,
    node: ConvertNode,
    upstream: _PortMeta,
    *,
    view_name: str,
    materialize: bool,
) -> _PortMeta:
    cfg = node.config
    col = cfg.column
    allowed = set(upstream.dimensions) | upstream.measures
    if col not in allowed:
        raise ProcessingError("invalid_config", "column", node_id=node.id)
    dtype = upstream.schema[col]
    q = _quote_ident(col)

    if cfg.target == "text":
        conv_expr = f"CAST({q} AS VARCHAR)"
    elif cfg.target == "date":
        if dtype == pl.String:
            fmt = {"iso": "%Y-%m-%d", "slash": "%Y/%m/%d", "compact": "%Y%m%d"}[cfg.date_format]
            fmt_lit = _sql_string_literal(fmt)
            bad = _fetch_one(
                con,
                f"SELECT 1 FROM {_quote_ident(upstream.view_name)} "
                f"WHERE {q} IS NOT NULL AND try_strptime({q}, {fmt_lit}) IS NULL LIMIT 1",
            )
            if bad is not None:
                raise ProcessingError("conversion_failed", "column", node_id=node.id)
            conv_expr = f"CAST(try_strptime({q}, {fmt_lit}) AS DATE)"
        elif dtype == pl.Date or isinstance(dtype, pl.Datetime):
            conv_expr = f"CAST({q} AS DATE)"
        else:
            raise ProcessingError("unsupported_conversion", "target", node_id=node.id)
    elif dtype.is_numeric() or dtype == pl.String:
        if cfg.target == "float":
            if dtype == pl.String:
                bad = _fetch_one(
                    con,
                    f"SELECT 1 FROM {_quote_ident(upstream.view_name)} "
                    f"WHERE {q} IS NOT NULL AND ("
                    f"trim({q}) != {q} OR TRY_CAST({q} AS DOUBLE) IS NULL OR NOT isfinite(TRY_CAST({q} AS DOUBLE))"
                    f") LIMIT 1",
                )
            elif _is_float_dtype(dtype):
                bad = _fetch_one(
                    con,
                    f"SELECT 1 FROM {_quote_ident(upstream.view_name)} "
                    f"WHERE {q} IS NOT NULL AND NOT isfinite(CAST({q} AS DOUBLE)) LIMIT 1",
                )
            else:
                bad = _fetch_one(
                    con,
                    f"SELECT 1 FROM {_quote_ident(upstream.view_name)} "
                    f"WHERE {q} IS NOT NULL AND ("
                    f"TRY_CAST({q} AS DOUBLE) IS NULL OR NOT isfinite(TRY_CAST({q} AS DOUBLE))"
                    f") LIMIT 1",
                )
            if bad is not None:
                raise ProcessingError("conversion_failed", "column", node_id=node.id)
            conv_expr = f"CAST({q} AS DOUBLE)"
        else:  # integer
            if dtype == pl.String:
                bad = _fetch_one(
                    con,
                    f"SELECT 1 FROM {_quote_ident(upstream.view_name)} "
                    f"WHERE {q} IS NOT NULL AND ("
                    f"NOT regexp_full_match({q}, '^[+-]?[0-9]+$') OR TRY_CAST({q} AS BIGINT) IS NULL"
                    f") LIMIT 1",
                )
                conv_expr = f"CAST({q} AS BIGINT)"
            elif _is_float_dtype(dtype):
                bad = _fetch_one(
                    con,
                    f"SELECT 1 FROM {_quote_ident(upstream.view_name)} "
                    f"WHERE {q} IS NOT NULL AND ("
                    f"NOT isfinite({q}) OR {q} != floor({q}) OR TRY_CAST({q} AS BIGINT) IS NULL"
                    f") LIMIT 1",
                )
                conv_expr = f"CAST({q} AS BIGINT)"
            elif isinstance(dtype, pl.Decimal):
                bad = _fetch_one(
                    con,
                    f"SELECT 1 FROM {_quote_ident(upstream.view_name)} "
                    f"WHERE {q} IS NOT NULL AND TRY_CAST(trunc({q}) AS BIGINT) IS NULL LIMIT 1",
                )
                conv_expr = f"CAST(trunc({q}) AS BIGINT)"
            else:
                bad = _fetch_one(
                    con,
                    f"SELECT 1 FROM {_quote_ident(upstream.view_name)} "
                    f"WHERE {q} IS NOT NULL AND TRY_CAST({q} AS BIGINT) IS NULL LIMIT 1",
                )
                conv_expr = f"CAST({q} AS BIGINT)"
            if bad is not None:
                raise ProcessingError("conversion_failed", "column", node_id=node.id)
    else:
        raise ProcessingError("unsupported_conversion", "target", node_id=node.id)

    exprs = [f"{conv_expr} AS {q}" if c == col else _quote_ident(c) for c in upstream.schema]
    sql = f"SELECT {', '.join(exprs)} FROM {_quote_ident(upstream.view_name)}"
    pq_path = None
    if materialize:
        pq_path, out_schema = _materialize_view_to_parquet(con, ws, sql=sql, view_name=view_name, tag=node.id)
    else:
        out_schema = _create_temp_view(con, sql=sql, view_name=view_name)

    measures = upstream.measures
    dimensions = upstream.dimensions
    if col in measures and not out_schema[col].is_numeric():
        measures = measures - {col}
        dimensions = (*dimensions, col)
    return replace(
        upstream,
        view_name=view_name,
        schema=out_schema,
        measures=measures,
        dimensions=dimensions,
        parquet_path=pq_path,
        notes=(),
    )


def _execute_clean_ooc(
    con: duckdb.DuckDBPyConnection,
    ws: OutOfCoreWorkspace,
    node: CleanNode,
    upstream: _PortMeta,
    *,
    view_name: str,
    materialize: bool,
) -> _PortMeta:
    cfg = node.config
    col = cfg.column
    allowed = set(upstream.dimensions) | upstream.measures
    if col not in allowed:
        raise ProcessingError("invalid_config", "column", node_id=node.id)
    dtype = upstream.schema[col]
    q = _quote_ident(col)
    public_width = len(upstream.dimensions) + len(upstream.measures)

    def _validate_target(target: str, *, allow_inplace: bool) -> bool:
        if not _FIELD_NAME_RE.fullmatch(target) or target == "suppressed":
            raise ProcessingError("invalid_config", "output_column", node_id=node.id)
        if target == col:
            if not allow_inplace:
                raise ProcessingError("invalid_config", "output_column", node_id=node.id)
            return False
        if target in upstream.schema or public_width + 1 > 64:
            raise ProcessingError("invalid_config", "output_column", node_id=node.id)
        return True

    if cfg.action in {"regex_replace", "regex_extract"}:
        if dtype != pl.String:
            raise ProcessingError("text_required", "column", node_id=node.id)
        assert cfg.pattern is not None
        too_long = _fetch_one(
            con,
            f"SELECT 1 FROM {_quote_ident(upstream.view_name)} "
            f"WHERE {q} IS NOT NULL AND length({q}) > {int(cfg.max_input_length)} LIMIT 1",
        )
        if too_long is not None:
            raise ProcessingError("regex_input_too_long", "column", node_id=node.id)
        default_target = col if cfg.action == "regex_replace" else f"{col}_extracted"
        target = cfg.output_column or default_target
        is_new = _validate_target(target, allow_inplace=True)
        pat_lit = _sql_string_literal(cfg.pattern)
        if cfg.action == "regex_replace":
            if not is_re2_pattern_equivalent_to_rust_regex(cfg.pattern):
                raise OutOfCoreError(
                    "unsupported_node",
                    "当前正则表达式含 Unicode/扩展语法，仅支持内存模式",
                    node_id=node.id,
                )
            re2_repl = rust_regex_replacement_to_re2(cfg.replacement)
            if re2_repl is None:
                raise OutOfCoreError("unsupported_node", "当前正则替换语法暂不支持外存引擎", node_id=node.id)
            repl_lit = _sql_string_literal(re2_repl)
            target_expr = f"regexp_replace({q}, {pat_lit}, {repl_lit}, 'g')"
        else:
            if not is_re2_extract_equivalent_to_rust_regex(cfg.pattern, cfg.group_index):
                raise OutOfCoreError(
                    "unsupported_node",
                    "当前正则提取含 Unicode/可选捕获语法，仅支持内存模式",
                    node_id=node.id,
                )
            grp_idx = int(cfg.group_index)
            target_expr = (
                f"CASE WHEN {q} IS NOT NULL AND regexp_matches({q}, {pat_lit}) "
                f"THEN regexp_extract({q}, {pat_lit}, {grp_idx}) ELSE NULL END"
            )
        target_q = _quote_ident(target)
        if is_new:
            exprs = [*(_quote_ident(c) for c in upstream.schema), f"{target_expr} AS {target_q}"]
            new_dims = (*upstream.dimensions, target)
        else:
            exprs = [f"{target_expr} AS {target_q}" if c == col else _quote_ident(c) for c in upstream.schema]
            new_dims = upstream.dimensions
        sql = f"SELECT {', '.join(exprs)} FROM {_quote_ident(upstream.view_name)}"
        pq_path = None
        try:
            if materialize:
                pq_path, out_schema = _materialize_view_to_parquet(con, ws, sql=sql, view_name=view_name, tag=node.id)
            else:
                out_schema = _create_temp_view(con, sql=sql, view_name=view_name)
        except duckdb.Error as exc:
            raise ProcessingError("conversion_failed", "column", node_id=node.id) from exc
        return replace(
            upstream,
            view_name=view_name,
            schema=out_schema,
            dimensions=new_dims,
            parquet_path=pq_path,
            notes=(),
        )

    # outlier_flag
    if not dtype.is_numeric():
        raise ProcessingError("numeric_required", "column", node_id=node.id)
    target = cfg.output_column or f"{col}_is_outlier"
    _validate_target(target, allow_inplace=False)
    target_q = _quote_ident(target)
    k = float(cfg.threshold if cfg.threshold is not None else (3.0 if cfg.method == "zscore" else 1.5))
    val_d = f"CAST({q} AS DOUBLE)"
    valid_sql = f"({q} IS NOT NULL AND isfinite({val_d}))"

    if cfg.method == "zscore":
        stats_row = _fetch_one(
            con,
            f"SELECT avg({val_d}), stddev_samp({val_d}) FROM {_quote_ident(upstream.view_name)} WHERE {valid_sql}",
        )
        mean_val = float(stats_row[0]) if stats_row is not None and stats_row[0] is not None else None
        std_val = float(stats_row[1]) if stats_row is not None and stats_row[1] is not None else None
        if mean_val is not None and std_val is not None and math.isfinite(std_val) and std_val > 0.0:
            flag_expr = (
                f"CASE WHEN {valid_sql} AND (abs({val_d} - {mean_val!r}) / {std_val!r}) > {k!r} "
                f"THEN TRUE ELSE FALSE END"
            )
        else:
            flag_expr = "FALSE"
    else:
        stats_row = _fetch_one(
            con,
            f"SELECT quantile_cont({val_d}, 0.25), quantile_cont({val_d}, 0.75) "
            f"FROM {_quote_ident(upstream.view_name)} WHERE {valid_sql}",
        )
        q1 = float(stats_row[0]) if stats_row is not None and stats_row[0] is not None else None
        q3 = float(stats_row[1]) if stats_row is not None and stats_row[1] is not None else None
        if q1 is not None and q3 is not None and math.isfinite(q1) and math.isfinite(q3):
            iqr = q3 - q1
            lo = q1 - k * iqr
            hi = q3 + k * iqr
            flag_expr = f"CASE WHEN {valid_sql} AND ({val_d} < {lo!r} OR {val_d} > {hi!r}) THEN TRUE ELSE FALSE END"
        else:
            flag_expr = "FALSE"

    base_exprs = [*(_quote_ident(c) for c in upstream.schema), f"{flag_expr} AS {target_q}"]
    base_sql = f"SELECT {', '.join(base_exprs)} FROM {_quote_ident(upstream.view_name)}"
    sql = f"SELECT * FROM ({base_sql}) AS _clean_flagged WHERE NOT {target_q}" if cfg.filter_outliers else base_sql
    pq_path = None
    if materialize or cfg.filter_outliers:
        pq_path, out_schema = _materialize_view_to_parquet(con, ws, sql=sql, view_name=view_name, tag=node.id)
    else:
        out_schema = _create_temp_view(con, sql=sql, view_name=view_name)
    return replace(
        upstream,
        view_name=view_name,
        schema=out_schema,
        dimensions=(*upstream.dimensions, target),
        parquet_path=pq_path,
        notes=(),
    )


def _normalize_sql_expr(expr_sql: str, operations: Sequence[str]) -> str:
    ws_lit = _sql_string_literal(_UNICODE_WHITESPACE_CHARS)
    ws_re_lit = _sql_string_literal(f"[{_UNICODE_WHITESPACE_CHARS}]+")
    cur = expr_sql
    for op in operations:
        if op == "strip":
            cur = f"trim({cur}, {ws_lit})"
        elif op == "lower":
            cur = f"lower({cur})"
        elif op == "upper":
            cur = f"upper({cur})"
        elif op == "collapse_space":
            cur = f"regexp_replace({cur}, {ws_re_lit}, ' ', 'g')"
    return cur


def _execute_standardize_ooc(
    con: duckdb.DuckDBPyConnection,
    ws: OutOfCoreWorkspace,
    node: StandardizeNode,
    upstream: _PortMeta,
    *,
    view_name: str,
    step_seq: int,
) -> _PortMeta:
    cfg = node.config
    col = cfg.column
    allowed = set(upstream.dimensions) | upstream.measures
    if col not in allowed:
        raise ValueError("标准化目标列不存在")
    if upstream.schema[col] != pl.String:
        raise ValueError("标准化目标列必须为文本类型")
    if not cfg.rules:
        raise ValueError("标准化规则列表不能为空")

    target = cfg.output_column or col
    if not _FIELD_NAME_RE.fullmatch(target) or target == "suppressed":
        raise ValueError("标准化输出列名无效")
    if target != col and target in upstream.schema:
        raise ValueError("标准化输出列与既有列冲突")

    conf_col = f"{target}_confidence"
    cand_col = f"{target}_candidates"
    if cfg.include_confidence:
        for extra_col in (conf_col, cand_col):
            if not _FIELD_NAME_RE.fullmatch(extra_col) or extra_col in upstream.schema or extra_col == target:
                raise ValueError("置信度或候选输出列名无效或与既有列冲突")

    existing_cols = set(upstream.schema)
    work_val = _unique_internal_col(existing_cols, "__ooc_std_val__")
    work_conf = _unique_internal_col(existing_cols, "__ooc_std_conf__")
    work_cand = _unique_internal_col(existing_cols, "__ooc_std_cand__")
    work_matched = _unique_internal_col(existing_cols, "__ooc_std_matched__")

    wv_q = _quote_ident(work_val)
    wc_q = _quote_ident(work_conf)
    wk_q = _quote_ident(work_cand)
    wm_q = _quote_ident(work_matched)
    orig_cols_sql = ", ".join(_quote_ident(c) for c in upstream.schema)
    orig_q = _quote_ident(col)

    cur_view = f"v_std_{step_seq}_0"
    con.execute(
        f"CREATE OR REPLACE TEMP VIEW {_quote_ident(cur_view)} AS "
        f"SELECT {orig_cols_sql}, "
        f"{orig_q} AS {wv_q}, "
        f"CAST(NULL AS DOUBLE) AS {wc_q}, "
        f"CAST(NULL AS VARCHAR) AS {wk_q}, "
        f"FALSE AS {wm_q} "
        f"FROM {_quote_ident(upstream.view_name)}"
    )

    has_lookup_rule = any(r.kind in {"exact_map", "fuzzy_synonym"} for r in cfg.rules)
    temp_tables: list[str] = []
    temp_stage_files: list[Path] = []
    try:
        for r_idx, rule in enumerate(cfg.rules, start=1):
            next_view = f"v_std_{step_seq}_{r_idx}"
            if rule.kind == "normalize":
                norm_expr = _normalize_sql_expr(wv_q, rule.operations)
                changed = f"({wv_q} IS NOT NULL AND {norm_expr} != {wv_q})"
                step_sql = (
                    f"SELECT {orig_cols_sql}, "
                    f"{norm_expr} AS {wv_q}, "
                    f"{wc_q}, {wk_q}, "
                    f"({wm_q} OR {changed}) AS {wm_q} "
                    f"FROM {_quote_ident(cur_view)}"
                )
            elif rule.kind == "regex_replace":
                assert rule.pattern is not None
                if not is_re2_pattern_equivalent_to_rust_regex(rule.pattern):
                    raise OutOfCoreError(
                        "unsupported_node",
                        "当前标准化正则含 Unicode/扩展语法，仅支持内存模式",
                        node_id=node.id,
                    )
                re2_repl = rust_regex_replacement_to_re2(rule.replacement)
                if re2_repl is None:
                    raise OutOfCoreError("unsupported_node", "当前正则替换语法暂不支持外存引擎", node_id=node.id)
                rep_expr = (
                    f"regexp_replace({wv_q}, {_sql_string_literal(rule.pattern)}, {_sql_string_literal(re2_repl)}, 'g')"
                )
                changed = f"({wv_q} IS NOT NULL AND {rep_expr} != {wv_q})"
                step_sql = (
                    f"SELECT {orig_cols_sql}, "
                    f"{rep_expr} AS {wv_q}, "
                    f"{wc_q}, {wk_q}, "
                    f"({wm_q} OR {changed}) AS {wm_q} "
                    f"FROM {_quote_ident(cur_view)}"
                )
            elif rule.kind == "exact_map":
                canonical_targets = list(dict.fromkeys(rule.mapping.values()))
                map_tbl = f"_std_map_{step_seq}_{r_idx}"
                tgt_tbl = f"_std_tgt_{step_seq}_{r_idx}"
                if rule.case_sensitive:
                    map_df = pl.DataFrame(
                        {"_k": list(rule.mapping.keys()), "_v": list(rule.mapping.values())},
                        schema={"_k": pl.String, "_v": pl.String},
                    )
                    tgt_df = pl.DataFrame({"_t": canonical_targets}, schema={"_t": pl.String})
                    key_expr = f"src.{wv_q}"
                else:
                    lower_map = {k.lower(): v for k, v in rule.mapping.items()}
                    lower_targets = list(dict.fromkeys(v.lower() for v in canonical_targets))
                    map_df = pl.DataFrame(
                        {"_k": list(lower_map.keys()), "_v": list(lower_map.values())},
                        schema={"_k": pl.String, "_v": pl.String},
                    )
                    tgt_df = pl.DataFrame({"_t": lower_targets}, schema={"_t": pl.String})
                    key_expr = f"lower(src.{wv_q})"
                con.register(f"{map_tbl}_arr", ArrowStreamAdapter(map_df))
                con.execute(f"CREATE TEMP TABLE {_quote_ident(map_tbl)} AS SELECT _k, _v FROM {map_tbl}_arr")
                con.unregister(f"{map_tbl}_arr")
                con.register(f"{tgt_tbl}_arr", ArrowStreamAdapter(tgt_df))
                con.execute(f"CREATE TEMP TABLE {_quote_ident(tgt_tbl)} AS SELECT _t FROM {tgt_tbl}_arr")
                con.unregister(f"{tgt_tbl}_arr")
                temp_tables.extend([map_tbl, tgt_tbl])

                src_cols_sql = ", ".join(f"src.{_quote_ident(c)}" for c in upstream.schema)
                mapped_expr = f"CASE WHEN m._k IS NOT NULL THEN m._v ELSE src.{wv_q} END"
                hit_expr = f"(src.{wv_q} IS NOT NULL AND (m._k IS NOT NULL OR tg._t IS NOT NULL))"
                step_sql = (
                    f"SELECT {src_cols_sql}, "
                    f"{mapped_expr} AS {wv_q}, "
                    f"CASE WHEN {hit_expr} THEN 1.0 ELSE src.{wc_q} END AS {wc_q}, "
                    f"CASE WHEN {hit_expr} THEN {mapped_expr} ELSE src.{wk_q} END AS {wk_q}, "
                    f"(src.{wm_q} OR {hit_expr}) AS {wm_q} "
                    f"FROM {_quote_ident(cur_view)} AS src "
                    f"LEFT JOIN {_quote_ident(map_tbl)} AS m ON {key_expr} = m._k "
                    f"LEFT JOIN {_quote_ident(tgt_tbl)} AS tg ON {key_expr} = tg._t"
                )
            else:  # fuzzy_synonym
                uniq_rows = con.execute(
                    f"SELECT DISTINCT {wv_q} FROM {_quote_ident(cur_view)} "
                    f"WHERE {wv_q} IS NOT NULL LIMIT {MAX_FUZZY_UNIQUE_VALUES + 1}"
                ).fetchall()
                if len(uniq_rows) > MAX_FUZZY_UNIQUE_VALUES:
                    raise ValueError(f"模糊匹配唯一值数量超过上限（{MAX_FUZZY_UNIQUE_VALUES}），请先归一化或分组")
                uniques = [str(r[0]) for r in uniq_rows]
                lookup_df = _fuzzy_lookup_frame(
                    uniques,
                    rule.canonical_values,
                    threshold=rule.threshold,
                    max_candidates=rule.max_candidates,
                )
                fuzz_tbl = f"_std_fuzz_{step_seq}_{r_idx}"
                con.register(f"{fuzz_tbl}_arr", ArrowStreamAdapter(lookup_df))
                con.execute(
                    f"CREATE TEMP TABLE {_quote_ident(fuzz_tbl)} AS "
                    f"SELECT _std_key, _std_mapped, _std_score, _std_cand, _std_matched FROM {fuzz_tbl}_arr"
                )
                con.unregister(f"{fuzz_tbl}_arr")
                temp_tables.append(fuzz_tbl)
                src_cols_sql = ", ".join(f"src.{_quote_ident(c)}" for c in upstream.schema)
                step_sql = (
                    f"SELECT {src_cols_sql}, "
                    f"COALESCE(f._std_mapped, src.{wv_q}) AS {wv_q}, "
                    f"COALESCE(f._std_score, src.{wc_q}) AS {wc_q}, "
                    f"COALESCE(f._std_cand, src.{wk_q}) AS {wk_q}, "
                    f"(src.{wm_q} OR COALESCE(f._std_matched, FALSE)) AS {wm_q} "
                    f"FROM {_quote_ident(cur_view)} AS src "
                    f"LEFT JOIN {_quote_ident(fuzz_tbl)} AS f ON src.{wv_q} = f._std_key"
                )

            if rule.kind in {"exact_map", "fuzzy_synonym"} and r_idx < len(cfg.rules):
                stage_path, _ = _materialize_view_to_parquet(
                    con, ws, sql=step_sql, view_name=next_view, tag=f"{node.id}_r{r_idx}"
                )
                temp_stage_files.append(stage_path)
            else:
                con.execute(f"CREATE OR REPLACE TEMP VIEW {_quote_ident(next_view)} AS {step_sql}")
            cur_view = next_view

        # 物化最终标准化中间态一次以同步计算变更统计与最终列输出，避免多规则链路重复求值
        final_stage_path, _ = _materialize_view_to_parquet(
            con,
            ws,
            sql=f"SELECT * FROM {_quote_ident(cur_view)}",
            view_name=f"v_std_{step_seq}_stage",
            tag=f"{node.id}_st",
        )
        temp_stage_files.append(final_stage_path)
        stage_view = f"v_std_{step_seq}_stage"

        stats_row = _fetch_one(
            con,
            f"SELECT "
            f"count(*), "
            f"SUM(CASE WHEN {orig_q} IS NOT NULL THEN 1 ELSE 0 END), "
            f"SUM(CASE WHEN {orig_q} IS NOT NULL AND {wv_q} != {orig_q} THEN 1 ELSE 0 END), "
            f"SUM(CASE WHEN {orig_q} IS NOT NULL AND NOT {wm_q} THEN 1 ELSE 0 END) "
            f"FROM {_quote_ident(stage_view)}",
        )
        total_rows = int(stats_row[0]) if stats_row is not None and stats_row[0] is not None else 0
        non_null_rows = int(stats_row[1]) if stats_row is not None and stats_row[1] is not None else 0
        changed_rows = int(stats_row[2]) if stats_row is not None and stats_row[2] is not None else 0
        unmatched_rows = (
            int(stats_row[3]) if has_lookup_rule and stats_row is not None and stats_row[3] is not None else 0
        )
        unchanged_rows = max(0, non_null_rows - changed_rows)
        change_ratio = round(changed_rows / non_null_rows, 6) if non_null_rows > 0 else 0.0
        stats = StandardizationStats(
            total_rows=total_rows,
            non_null_rows=non_null_rows,
            changed_rows=changed_rows,
            unchanged_rows=unchanged_rows,
            unmatched_rows=unmatched_rows,
            change_ratio=change_ratio,
        )

        target_q = _quote_ident(target)
        out_exprs: list[str] = []
        for c in upstream.schema:
            if c == target:
                out_exprs.append(f"{wv_q} AS {target_q}")
            else:
                out_exprs.append(_quote_ident(c))
        if target != col:
            out_exprs.append(f"{wv_q} AS {target_q}")
        if cfg.include_confidence:
            default_conf = "0.0" if has_lookup_rule else "1.0"
            out_exprs.append(
                f"CASE WHEN {orig_q} IS NOT NULL THEN COALESCE({wc_q}, {default_conf}) "
                f"ELSE CAST(NULL AS DOUBLE) END AS {_quote_ident(conf_col)}"
            )
            out_exprs.append(
                f"CASE WHEN {orig_q} IS NOT NULL THEN {wk_q} ELSE CAST(NULL AS VARCHAR) END AS {_quote_ident(cand_col)}"
            )

        out_sql = f"SELECT {', '.join(out_exprs)} FROM {_quote_ident(stage_view)}"
        pq_path, out_schema = _materialize_view_to_parquet(con, ws, sql=out_sql, view_name=view_name, tag=node.id)
    finally:
        for tbl in temp_tables:
            with contextlib.suppress(duckdb.Error):
                con.execute(f"DROP TABLE IF EXISTS {_quote_ident(tbl)}")
        for fp in temp_stage_files:
            with contextlib.suppress(OSError):
                fp.unlink()

    dims = list(upstream.dimensions)
    measures = set(upstream.measures)
    if target in measures:
        measures.remove(target)
    if target not in dims:
        dims.append(target)
    if cfg.include_confidence:
        measures.add(conf_col)
        dims.append(cand_col)
    if len(dims) + len(measures) > 64 or "suppressed" in out_schema:
        raise ValueError("输出列无效")
    notes = (
        f"规则变更统计：共处理 {stats.total_rows} 行（非空 {stats.non_null_rows} 行），"
        f"变更 {stats.changed_rows} 行（{stats.change_ratio * 100:.1f}%），未命中 {stats.unmatched_rows} 行",
    )
    return replace(
        upstream,
        view_name=view_name,
        schema=out_schema,
        measures=frozenset(measures),
        dimensions=tuple(dims),
        parquet_path=pq_path,
        notes=notes,
    )


def _execute_formula_ooc(
    con: duckdb.DuckDBPyConnection,
    ws: OutOfCoreWorkspace,
    node: FormulaNode,
    upstream: _PortMeta,
    *,
    view_name: str,
    materialize: bool,
) -> _PortMeta:
    alias = node.config.alias
    if alias in upstream.schema or alias in {DEPARTMENT_KEY, "suppressed"} or len(upstream.schema) >= 64:
        raise ValueError("公式输出列名冲突或列数超限")
    allowed = set(upstream.measures) | set(upstream.dimensions)
    formula_sql = _compile_formula_sql(node.config.expression, allowed)
    exprs = [*(_quote_ident(c) for c in upstream.schema), f"{formula_sql} AS {_quote_ident(alias)}"]
    sql = f"SELECT {', '.join(exprs)} FROM {_quote_ident(upstream.view_name)}"
    pq_path = None
    if materialize:
        pq_path, out_schema = _materialize_view_to_parquet(con, ws, sql=sql, view_name=view_name, tag=node.id)
    else:
        out_schema = _create_temp_view(con, sql=sql, view_name=view_name)
    if out_schema[alias].is_numeric():
        return replace(
            upstream,
            view_name=view_name,
            schema=out_schema,
            measures=upstream.measures | {alias},
            parquet_path=pq_path,
            notes=(),
        )
    return replace(
        upstream,
        view_name=view_name,
        schema=out_schema,
        dimensions=(*upstream.dimensions, alias),
        parquet_path=pq_path,
        notes=(),
    )


def _execute_single_node_ooc(
    con: duckdb.DuckDBPyConnection,
    ws: OutOfCoreWorkspace,
    node: Node,
    upstream: _PortMeta,
    params: Mapping[str, Scalar],
    *,
    max_output_rows: int,
    port: str,
    view_name: str,
    materialize: bool,
    step_seq: int = 0,
) -> _PortMeta:
    if isinstance(node, OutputNode):
        return upstream

    if isinstance(node, ChartNode):
        chart = node.config
        if not upstream.grouped:
            raise ValueError("图表只能展示汇总结果")
        if len(set(chart.measures)) != len(chart.measures) or not set(chart.measures) <= upstream.measures:
            raise ValueError("请选择互不重复的汇总度量")
        return upstream

    if isinstance(node, UniqueNode):
        allowed = set(upstream.dimensions) | upstream.measures
        keys = node.config.keys
        if not set(keys) <= allowed or len(set(keys)) != len(keys):
            raise ProcessingError("invalid_config", "keys", node_id=node.id)
        _check_missing_keys(con, upstream.view_name, upstream.schema, keys, node_id=node.id)
        subset = [ROW_DEPARTMENT, *keys] if ROW_DEPARTMENT in upstream.schema else list(keys)
        grp_sql = ", ".join(_quote_ident(k) for k in subset)
        dup = _fetch_one(
            con,
            f"SELECT 1 FROM {_quote_ident(upstream.view_name)} GROUP BY {grp_sql} HAVING count(*) > 1 LIMIT 1",
        )
        if dup is not None:
            raise ProcessingError("duplicate_key", "keys", node_id=node.id)
        return upstream

    if isinstance(node, DeduplicateNode):
        allowed = set(upstream.dimensions) | upstream.measures
        keys = node.config.keys
        order_col = node.config.order_by
        if not set(keys) <= allowed or len(set(keys)) != len(keys):
            raise ProcessingError("invalid_config", "keys", node_id=node.id)
        if order_col not in allowed:
            raise ProcessingError("invalid_config", "order_by", node_id=node.id)
        _check_missing_keys(con, upstream.view_name, upstream.schema, keys, node_id=node.id)

        subset = [ROW_DEPARTMENT, *keys] if ROW_DEPARTMENT in upstream.schema else list(keys)
        all_cols = list(upstream.schema)
        rest = sorted(set(all_cols) - {order_col})
        order_dir = "DESC" if node.config.descending else "ASC"
        order_items = [
            f"{_quote_ident(order_col)} {order_dir} NULLS LAST",
            *(f"{_quote_ident(c)} ASC NULLS LAST" for c in rest),
        ]
        cols_sql = ", ".join(_quote_ident(c) for c in all_cols)
        grp_sql = ", ".join(_quote_ident(c) for c in subset)
        # 两阶段解耦外存去重，避免单条 SQL 内窗口分区与全量排序同时争抢内存预算：
        # 阶段 1：QUALIFY row_number() OVER (PARTITION BY ... ORDER BY ...) = 1 落盘释放分区缓冲；
        # 阶段 2：按相同确定性排序键外存归并排序（与 processing.py maintain_order=True 一致），
        # 完成后立即删除阶段 1 临时文件。
        order_clause = ", ".join(order_items)
        stage1_sql = (
            f"SELECT {cols_sql} FROM {_quote_ident(upstream.view_name)} "
            f"QUALIFY row_number() OVER (PARTITION BY {grp_sql} ORDER BY {order_clause}) = 1"
        )
        stage1_path = ws.allocate_output_parquet(f"{node.id}_s1")
        rg_size = _parquet_row_group_size(ws)
        try:
            con.execute(
                f"COPY ({stage1_sql}) TO {_sql_string_literal(stage1_path.as_posix())} "
                f"(FORMAT PARQUET, ROW_GROUP_SIZE {rg_size})"
            )
            ws.assert_disk_budget()
            stage2_sql = (
                f"SELECT * FROM read_parquet({_sql_string_literal(stage1_path.as_posix())}) ORDER BY {order_clause}"
            )
            pq_path, out_schema = _materialize_view_to_parquet(
                con, ws, sql=stage2_sql, view_name=view_name, tag=node.id
            )
        finally:
            with contextlib.suppress(OSError):
                stage1_path.unlink()
        return replace(upstream, view_name=view_name, schema=out_schema, parquet_path=pq_path)

    if isinstance(node, TrimNode):
        col = node.config.column
        allowed = set(upstream.dimensions) | upstream.measures
        if col not in allowed:
            raise ProcessingError("invalid_config", "column", node_id=node.id)
        if upstream.schema[col] != pl.String:
            raise ProcessingError("text_required", "column", node_id=node.id)
        fn = {"both": "trim", "start": "ltrim", "end": "rtrim"}[node.config.side]
        ws_lit = _sql_string_literal(_UNICODE_WHITESPACE_CHARS)
        exprs = [
            f"{fn}({_quote_ident(c)}, {ws_lit}) AS {_quote_ident(c)}" if c == col else _quote_ident(c)
            for c in upstream.schema
        ]
        sql = f"SELECT {', '.join(exprs)} FROM {_quote_ident(upstream.view_name)}"
        pq_path = None
        if materialize:
            pq_path, out_schema = _materialize_view_to_parquet(con, ws, sql=sql, view_name=view_name, tag=node.id)
        else:
            out_schema = _create_temp_view(con, sql=sql, view_name=view_name)
        return replace(upstream, view_name=view_name, schema=out_schema, parquet_path=pq_path)

    if isinstance(node, MissingNode):
        col = node.config.column
        allowed = set(upstream.dimensions) | upstream.measures
        if col not in allowed:
            raise ProcessingError("invalid_config", "column", node_id=node.id)
        dtype = upstream.schema[col]
        q = _quote_ident(col)
        miss_cond = f"({q} IS NULL OR isnan({q}))" if _is_float_dtype(dtype) else f"({q} IS NULL)"
        action = node.config.action
        if action == "reject":
            found = _fetch_one(
                con,
                f"SELECT 1 FROM {_quote_ident(upstream.view_name)} WHERE {miss_cond} LIMIT 1",
            )
            if found is not None:
                raise ProcessingError("missing_value", "column", node_id=node.id)
            return upstream
        if action == "drop":
            sql = f"SELECT * FROM {_quote_ident(upstream.view_name)} WHERE NOT {miss_cond}"
        elif action == "zero":
            if not _is_numeric_dtype(dtype):
                raise ProcessingError("invalid_fill", "action", node_id=node.id)
            zero_lit = "0.0" if _is_float_dtype(dtype) else "0"
            exprs = [
                f"CASE WHEN {miss_cond} THEN {zero_lit} ELSE {q} END AS {q}" if c == col else _quote_ident(c)
                for c in upstream.schema
            ]
            sql = f"SELECT {', '.join(exprs)} FROM {_quote_ident(upstream.view_name)}"
        else:
            if dtype != pl.String:
                raise ProcessingError("invalid_fill", "action", node_id=node.id)
            exprs = [
                f"CASE WHEN {miss_cond} THEN '' ELSE {q} END AS {q}" if c == col else _quote_ident(c)
                for c in upstream.schema
            ]
            sql = f"SELECT {', '.join(exprs)} FROM {_quote_ident(upstream.view_name)}"
        pq_path = None
        if materialize:
            pq_path, out_schema = _materialize_view_to_parquet(con, ws, sql=sql, view_name=view_name, tag=node.id)
        else:
            out_schema = _create_temp_view(con, sql=sql, view_name=view_name)
        return replace(upstream, view_name=view_name, schema=out_schema, parquet_path=pq_path)

    if isinstance(node, ConvertNode):
        return _execute_convert_ooc(con, ws, node, upstream, view_name=view_name, materialize=materialize)

    if isinstance(node, CleanNode):
        return _execute_clean_ooc(con, ws, node, upstream, view_name=view_name, materialize=materialize)

    if isinstance(node, StandardizeNode):
        return _execute_standardize_ooc(con, ws, node, upstream, view_name=view_name, step_seq=step_seq)

    if isinstance(node, FormulaNode):
        return _execute_formula_ooc(con, ws, node, upstream, view_name=view_name, materialize=materialize)

    if isinstance(node, FilterNode | SplitNode):
        cond = node.config
        if cond.column not in upstream.schema:
            raise ValueError("筛选列或参数无效")
        dtype = upstream.schema[cond.column]
        if cond.op in {"in", "not_in"}:
            if not cond.values or cond.parameter is not None or cond.value is not None:
                raise ValueError("筛选列或参数无效")
            pred = _sql_filter_in_predicate(cond.column, dtype, cond.op, cond.values, scope_kind=upstream.scope_kind)
        else:
            if (cond.parameter is None) == (cond.value is None):
                raise ValueError("筛选列或参数无效")
            if cond.parameter is not None:
                if cond.parameter not in params:
                    raise ValueError("缺少运行时参数")
                value = params[cond.parameter]
                pred = _sql_filter_predicate(
                    cond.column, dtype, cond.op, value, scope_kind=upstream.scope_kind, is_literal=False
                )
            else:
                assert cond.value is not None
                pred = _sql_filter_predicate(
                    cond.column, dtype, cond.op, cond.value, scope_kind=upstream.scope_kind, is_literal=True
                )
        where_expr = f"NOT ({pred})" if port == "unmatched" else pred
        sql = f"SELECT * FROM {_quote_ident(upstream.view_name)} WHERE {where_expr}"
        pq_path = None
        if materialize:
            pq_path, out_schema = _materialize_view_to_parquet(
                con, ws, sql=sql, view_name=view_name, tag=f"{node.id}_{port}"
            )
        else:
            out_schema = _create_temp_view(con, sql=sql, view_name=view_name)
        return replace(upstream, view_name=view_name, schema=out_schema, parquet_path=pq_path)

    if isinstance(node, AggregateNode):
        cfg = node.config
        groups = list(cfg.groups)
        if len(groups) != len(set(groups)) or not set(groups) <= set(upstream.dimensions):
            raise ValueError("分组维度无效")
        names = set(groups)
        select_items = [_quote_ident(g) for g in groups]
        new_measures: set[str] = set()
        for m in cfg.measures:
            if m.alias in names or m.alias == "suppressed":
                raise ValueError("输出列名冲突")
            names.add(m.alias)
            new_measures.add(m.alias)
            if m.op == "distinct_person":
                raise ValueError("去重人数需要涉人数据")
            if m.op == "count" and not m.column:
                expr = "count(*)"
            elif m.column in upstream.measures:
                if m.op in ("sum", "avg") and not _is_numeric_dtype(upstream.schema[m.column]):
                    raise ValueError("汇总度量必须为数值列")
                expr = f"{m.op}({_quote_ident(m.column)})"
            else:
                raise ValueError("请选择获批度量")
            select_items.append(f"{expr} AS {_quote_ident(m.alias)}")

        group_sql = f" GROUP BY {', '.join(_quote_ident(g) for g in groups)}" if groups else ""
        sql = f"SELECT {', '.join(select_items)} FROM {_quote_ident(upstream.view_name)}{group_sql}"
        pq_path, out_schema = _materialize_view_to_parquet(con, ws, sql=sql, view_name=view_name, tag=node.id)
        cnt_row = _fetch_one(con, f"SELECT count(*) FROM {_quote_ident(view_name)}")
        if cnt_row is not None and int(cnt_row[0]) > max_output_rows:
            raise LimitExceeded("分析结果超过行数上限")
        return _PortMeta(
            view_name=view_name,
            schema=out_schema,
            measures=frozenset(new_measures),
            dimensions=tuple(groups),
            grouped=True,
            scope_kind=upstream.scope_kind,
            department_domain=None,
            department_identity=None,
            authorized_departments=None,
            combine_allowed=False,
            cross_source_combine=False,
            code_allowed=upstream.code_allowed,
            restricted=upstream.restricted,
            parquet_path=pq_path,
        )

    if isinstance(node, RatioNode):
        ratio = node.config
        if (
            not upstream.grouped
            or not {ratio.numerator, ratio.denominator} <= upstream.measures
            or ratio.alias in upstream.schema
        ):
            raise ValueError("比值需要两个汇总数值列")
        num_q = _quote_ident(ratio.numerator)
        den_q = _quote_ident(ratio.denominator)
        alias_q = _quote_ident(ratio.alias)
        ratio_expr = (
            f"CASE WHEN {den_q} IS NOT NULL AND {den_q} != 0 "
            f"THEN CAST({num_q} AS DOUBLE) / CAST({den_q} AS DOUBLE) ELSE NULL END AS {alias_q}"
        )
        cols = [_quote_ident(c) for c in upstream.schema]
        sql = f"SELECT {', '.join(cols)}, {ratio_expr} FROM {_quote_ident(upstream.view_name)}"
        pq_path = None
        if materialize:
            pq_path, out_schema = _materialize_view_to_parquet(con, ws, sql=sql, view_name=view_name, tag=node.id)
        else:
            out_schema = _create_temp_view(con, sql=sql, view_name=view_name)
        return replace(
            upstream,
            view_name=view_name,
            schema=out_schema,
            measures=upstream.measures | {ratio.alias},
            parquet_path=pq_path,
        )

    if isinstance(node, SelectNode):
        mapping = node.config.columns
        if not mapping.keys() <= set(upstream.schema):
            raise ValueError("选列不存在")
        dims = tuple(mapping[g] for g in upstream.dimensions if g in mapping)
        exprs = [f"{_quote_ident(src)} AS {_quote_ident(dst)}" for src, dst in mapping.items()]
        if ROW_DEPARTMENT in upstream.schema:
            exprs.append(_quote_ident(ROW_DEPARTMENT))
        sql = f"SELECT {', '.join(exprs)} FROM {_quote_ident(upstream.view_name)}"
        pq_path = None
        if materialize:
            pq_path, out_schema = _materialize_view_to_parquet(con, ws, sql=sql, view_name=view_name, tag=node.id)
        else:
            out_schema = _create_temp_view(con, sql=sql, view_name=view_name)
        new_measures = frozenset(out_schema) - set(dims) - {ROW_DEPARTMENT}
        if len(dims) + len(new_measures) > 64 or "suppressed" in out_schema:
            raise ValueError("输出列无效")
        return replace(
            upstream,
            view_name=view_name,
            schema=out_schema,
            dimensions=dims,
            measures=new_measures,
            parquet_path=pq_path,
        )

    if isinstance(node, SortNode):
        col = node.config.column
        if col not in upstream.schema:
            raise ValueError("排序列不存在")
        direction = "DESC" if node.config.descending else "ASC"
        # Polars DataFrame.sort(col, descending=...) 默认 nulls_last=False（空值始终在前）。
        sql = f"SELECT * FROM {_quote_ident(upstream.view_name)} ORDER BY {_quote_ident(col)} {direction} NULLS FIRST"
        pq_path, out_schema = _materialize_view_to_parquet(con, ws, sql=sql, view_name=view_name, tag=node.id)
        return replace(upstream, view_name=view_name, schema=out_schema, parquet_path=pq_path)

    raise OutOfCoreError("unsupported_node", f"外存引擎暂不支持节点类型：{node.type}", node_id=node.id)


def _source_read_sql(source: StagedSource) -> str:
    cols_sql = ", ".join(_quote_ident(c) for c in source.schema)
    path_list = ", ".join(_sql_string_literal(p.as_posix()) for p in source.paths)
    if source.format == "parquet":
        return f"SELECT {cols_sql} FROM read_parquet([{path_list}])"
    # 严禁依赖 CSV auto_detect 猜测类型（避免将声明为字符串的数字编码丢前导零或合并分组），
    # 必须按 source.schema 为全部声明列显式锁定 DuckDB 类型。
    types_entries = ", ".join(
        f"{_sql_string_literal(col)}: {_sql_string_literal(_polars_dtype_to_duckdb_type(dtype))}"
        for col, dtype in source.schema.items()
    )
    return f"SELECT {cols_sql} FROM read_csv([{path_list}], header=true, types={{{types_entries}}})"


def _create_verified_source_view(
    con: duckdb.DuckDBPyConnection,
    src: StagedSource,
    *,
    view_name: str,
    max_source_rows: int,
    node_id: str,
) -> dict[str, pl.DataType]:
    """创建源视图并强制执行部门行范围过滤与源行数上限校验，不依赖调用方口头承诺已预裁。"""
    raw_view = f"{view_name}_raw"
    raw_schema = _create_temp_view(con, sql=_source_read_sql(src), view_name=raw_view)

    # 校验底层文件列类型与声明 schema 一致（防 CSV/Parquet 类型漂移）
    for col, expected_dtype in src.schema.items():
        if raw_schema.get(col) != expected_dtype:
            raise OutOfCoreError(
                "invalid_source",
                f"数据源列「{col}」实际类型与声明结构不一致",
                node_id=node_id,
            )

    # 引擎内纵深防御：若源带有部门域或行级部门归属标识，强制在源入口校验非空并过滤授权部门集合。
    enforce_dept = src.scope_kind == "department_domain" or src.department_identity == ROW_DEPARTMENT
    if enforce_dept:
        if (
            src.department_identity != ROW_DEPARTMENT
            or raw_schema.get(ROW_DEPARTMENT) != pl.String
            or src.authorized_departments is None
        ):
            raise CombinationError("missing_department", node_id=node_id)
        null_dept = _fetch_one(
            con,
            f"SELECT 1 FROM {_quote_ident(raw_view)} WHERE {_quote_ident(ROW_DEPARTMENT)} IS NULL LIMIT 1",
        )
        if null_dept is not None:
            raise CombinationError("missing_department", node_id=node_id)
        if src.authorized_departments:
            allowed_sql = ", ".join(_sql_string_literal(d) for d in sorted(src.authorized_departments))
            where_sql = f"{_quote_ident(ROW_DEPARTMENT)} IN ({allowed_sql})"
        else:
            where_sql = "FALSE"
        out_schema = _create_temp_view(
            con,
            sql=f"SELECT * FROM {_quote_ident(raw_view)} WHERE {where_sql}",
            view_name=view_name,
        )
    else:
        out_schema = _create_temp_view(
            con,
            sql=f"SELECT * FROM {_quote_ident(raw_view)}",
            view_name=view_name,
        )

    # 强制执行源行数上限（同时受 workspace.config.max_source_rows 与 limits.source_max_rows 约束）
    cnt_row = _fetch_one(con, f"SELECT count(*) FROM {_quote_ident(view_name)}")
    if cnt_row is not None and int(cnt_row[0]) > max_source_rows:
        raise LimitExceeded("分析输入超过行数上限")
    return out_schema


def _needed_ports(node: Node, graph: PlanGraph, selected_port: str | None) -> list[str]:
    out: list[str] = []
    for port in node.info.outputs:
        if not graph.target:
            out.append(port.name)
        elif node.id == graph.target:
            if selected_port is None or port.name == selected_port:
                out.append(port.name)
        elif any(e.source == node.id and e.source_port == port.name for n in graph.order for e in graph.inputs[n.id]):
            out.append(port.name)
    return out


def execute_out_of_core_plan(
    plan: Plan,
    sources: Mapping[UUID, StagedSource],
    workspace: OutOfCoreWorkspace,
    *,
    limits: Limits,
    params: Mapping[str, Scalar] | None = None,
    target: str | None = None,
    port: str | None = None,
    full_target_rows: bool = False,
    check_cancelled: Callable[[], None] | None = None,
    on_node_start: Callable[[Node], None] | None = None,
    on_port_output: Callable[[Node, str, OutOfCorePortOutput], None] | None = None,
) -> OutOfCorePlanResult:
    """在受控外存工作空间内按拓扑序执行分析计划（支持多分支共享外存中间结果与自动溢盘）。"""
    # 1. 硬守护临时上传表格零落盘红线：任何 ExcelNode 或 local_excel 立即在写盘前拒绝
    for node in plan.nodes:
        workspace.reject_local_excel(node=node)
    for src in sources.values():
        workspace.reject_local_excel(scope_kind=src.scope_kind)

    graph = PlanGraph(plan, target)
    if graph.issues:
        raise OutOfCoreError("invalid_plan", f"分析计划结构无效：{graph.issues[0].code}")

    missing_sources = [sid for sid in graph.input_ids if sid not in sources]
    if missing_sources:
        raise OutOfCoreError("invalid_source", "缺少分析计划所需的已暂存持久数据源")

    # 统计每个 (node_id, port) 的下游扇出数，>=2 时物化 Parquet 避免重复计算
    fanout: dict[Address, int] = defaultdict(int)
    for node in graph.order:
        for edge in graph.inputs[node.id]:
            fanout[(edge.source, edge.source_port)] += 1

    allowed_files: list[Path] = []
    for sid in sorted(graph.input_ids):
        allowed_files.extend(sources[sid].paths)

    effective_timeout = min(float(workspace.config.timeout_seconds), float(limits.timeout_seconds))
    effective_max_source = min(workspace.config.max_source_rows, limits.source_max_rows)
    effective_max_output = min(workspace.config.max_output_rows, limits.max_rows)
    deadline = monotonic() + effective_timeout
    resolved_params = dict(params or {})

    outputs: dict[Address, OutOfCorePortOutput] = {}

    with workspace.open_duckdb(allowed_files=allowed_files) as con:
        timer = Timer(effective_timeout, con.interrupt)
        timer.start()
        try:
            port_metas: dict[Address, _PortMeta] = {}
            step_seq = 0
            for node in graph.order:
                if check_cancelled is not None:
                    check_cancelled()
                if monotonic() >= deadline:
                    raise TimeoutError("分析外存计算超时")
                if on_node_start is not None:
                    on_node_start(node)

                for out_port in _needed_ports(node, graph, port):
                    step_seq += 1
                    vname = f"v_ooc_{step_seq}"
                    should_materialize = fanout[(node.id, out_port)] >= 2

                    if isinstance(node, DatasetNode):
                        src = sources[node.source_id]
                        out_schema = _create_verified_source_view(
                            con,
                            src,
                            view_name=vname,
                            max_source_rows=effective_max_source,
                            node_id=node.id,
                        )
                        meta = _PortMeta(
                            view_name=vname,
                            schema=out_schema,
                            measures=src.measures,
                            dimensions=src.dimensions,
                            grouped=False,
                            scope_kind=src.scope_kind,
                            department_domain=src.department_domain,
                            department_identity=src.department_identity,
                            authorized_departments=src.authorized_departments,
                            combine_allowed=src.combine_allowed,
                            cross_source_combine=src.cross_source_combine,
                            code_allowed=src.code_allowed,
                            restricted=src.restricted,
                            parquet_path=src.paths[0] if len(src.paths) == 1 else None,
                        )
                    elif isinstance(node, SourceNode):
                        workspace.reject_local_excel(node=node)
                        raise OutOfCoreError("unsupported_node", f"不支持的来源节点：{node.type}", node_id=node.id)
                    elif isinstance(node, JoinNode | UnionNode):
                        in_metas = [port_metas[(e.source, e.source_port)] for e in graph.inputs[node.id]]
                        meta = _execute_combine_ooc(
                            con,
                            workspace,
                            node,
                            in_metas,
                            max_source_rows=effective_max_source,
                            max_output_rows=effective_max_output,
                            view_name=vname,
                            materialize=should_materialize,
                        )
                    else:
                        (edge,) = graph.inputs[node.id]
                        upstream = port_metas[(edge.source, edge.source_port)]
                        meta = _execute_single_node_ooc(
                            con,
                            workspace,
                            node,
                            upstream,
                            resolved_params,
                            max_output_rows=effective_max_output,
                            port=out_port,
                            view_name=vname,
                            materialize=should_materialize,
                            step_seq=step_seq,
                        )

                    port_metas[(node.id, out_port)] = meta
                    workspace.assert_disk_budget()

                    if monotonic() >= deadline:
                        raise TimeoutError("分析外存计算超时")

                    # 读取输出端口：
                    # 1. 受限来源未汇总明细严禁外显任何行（仅返回零行结构，schema_only=True）；
                    # 2. 汇总端口校验 <= effective_max_output 后全量返回；
                    # 3. 非受限明细端口仅在显式 full_target_rows 目标下校验并全量返回，否则严格按样本上限（<=50）截取。
                    pub_cols = meta.public_columns
                    pub_sql = ", ".join(_quote_ident(c) for c in pub_cols)
                    cnt_row = _fetch_one(con, f"SELECT count(*) FROM {_quote_ident(meta.view_name)}")
                    total_rows = int(cnt_row[0]) if cnt_row is not None else 0

                    is_selected_target = (
                        full_target_rows
                        and target is not None
                        and node.id == target
                        and (port is None or out_port == port)
                    )
                    suppress_restricted_detail = meta.restricted and not meta.grouped
                    if suppress_restricted_detail:
                        fetch_limit = 0
                    elif meta.grouped or is_selected_target:
                        if total_rows > effective_max_output:
                            raise LimitExceeded("分析结果超过行数上限")
                        fetch_limit = effective_max_output
                    else:
                        fetch_limit = min(_PREVIEW_SAMPLE_CAP, effective_max_output)

                    frame = pl.DataFrame(
                        con.sql(f"SELECT {pub_sql} FROM {_quote_ident(meta.view_name)} LIMIT {fetch_limit}")
                    )
                    port_output = OutOfCorePortOutput(
                        frame=frame,
                        grouped=meta.grouped,
                        row_count=total_rows,
                        dimensions=meta.dimensions,
                        measures=meta.measures,
                        parquet_path=meta.parquet_path,
                        restricted=meta.restricted,
                        schema_only=suppress_restricted_detail,
                        notes=meta.notes,
                    )
                    outputs[(node.id, out_port)] = port_output
                    if on_port_output is not None:
                        on_port_output(node, out_port, port_output)
        except duckdb.InterruptException:
            raise TimeoutError("分析外存计算超时") from None
        except duckdb.OutOfMemoryException:
            raise LimitExceeded("分析外存计算超过内存或临时空间上限") from None
        except duckdb.PermissionException as exc:
            raise OutOfCoreError("sandbox_violation", f"外存引擎拒绝未授权文件或外部访问：{exc}") from None
        finally:
            timer.cancel()
            timer.join()

    return OutOfCorePlanResult(
        outputs=outputs,
        peak_spill_bytes=workspace.peak_spill_bytes,
        peak_disk_bytes=workspace.peak_disk_bytes,
    )


__all__ = [
    "OOC_SUPPORTED_NODE_TYPES",
    "OOC_SUPPORTED_TYPE_NAMES",
    "OutOfCoreConfig",
    "OutOfCoreError",
    "OutOfCorePlanResult",
    "OutOfCorePortOutput",
    "OutOfCoreWorkspace",
    "StagedSource",
    "execute_out_of_core_plan",
    "node_config_supports_out_of_core",
    "rust_regex_replacement_to_re2",
    "scan_staged_source_lazy",
]
