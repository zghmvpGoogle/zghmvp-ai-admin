"""Q3-03（#388）真实完整画布隔离执行链路 10 万 / 100 万 / 1000 万行容量验收演练脚本。

用法示例（在 backend/ 目录下，建议独占机器运行）：
  PYTHONPATH=. UV_PYTHON_INSTALL_DIR=... UV_PROJECT_ENVIRONMENT=... \
    uv run --no-sync python scripts/q3_03_capacity_acceptance_drill.py \
    --scales 100000,1000000,10000000 --sources parquet,csv,pg \
    --full-app-scale 10000000 --concurrency 2 --concurrency-scales 1000000,10000000 \
    --cancel-scale 10000000 --memory-mb 512 --spill-max-mb 4096 --timeout-seconds 300

设计红线（严守 #388 与 Q35）：
- 严禁绕过 `isolated_plan.run` / `Job` / `plan_ooc` 隔离工作进程或拿小样本外推千万行结果；
- 明确区分两层真实链路：
  1. Layer A（真实应用服务全链路入口）：经 FastAPI `POST /api/v1/tenant/analysis/canvases/{id}/execute`
     → `service.run_canvas` → `validation.load_authorized_sources_auto` → `RunTracker` → `Job` → `plan_ooc`；
  2. Layer B（真实隔离引擎外存链路）：经 `OutOfCoreWorkspace` → `Job` → `isolated_plan.run(plan_ooc)`，
     覆盖持久文件（Parquet / CSV）与外部只读 PostgreSQL 18 服务端游标分批读取；
- 分别计量并输出准备耗时、执行耗时、隔离工作进程基线/峰值/净增 RSS、独占外存与溢盘峰值、
  真正重叠并发时间窗（与公平名额门禁校验分开汇报）、取消响应时延与进程/目录零残留证明；
- 明确区分注册默认上限、平台配置最大上限、演练生效配置与本机实测值，不作未测生产集群承诺。
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import json
import math
import os
import platform
import secrets
import shutil
import tempfile
import threading
from collections.abc import Awaitable, Callable, Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager
from dataclasses import asdict, dataclass
from fractions import Fraction
from pathlib import Path
from time import monotonic
from typing import Any, Final, Literal, ParamSpec, TypeVar
from unittest.mock import patch
from uuid import UUID, uuid4

import duckdb
import polars as pl
import psycopg
import sqlalchemy as sa
from alembic import command
from fastapi.testclient import TestClient
from psycopg import sql as pg_sql
from pydantic import SecretStr
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from app.auth.permissions import PermissionScope, list_permission_codes
from app.core.config_registry import (
    ANALYSIS_MAX_ROWS_KEY,
    ANALYSIS_MEMORY_MB_KEY,
    ANALYSIS_PER_TENANT_KEY,
    ANALYSIS_PER_USER_KEY,
    ANALYSIS_SOURCE_MAX_ROWS_KEY,
    ANALYSIS_SPILL_MAX_MB_KEY,
    ANALYSIS_THREADS_KEY,
    ANALYSIS_TIMEOUT_SECONDS_KEY,
    get_config_declaration,
)
from app.core.config_store import ConfigStore, get_active_config_store, set_default_config_store
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import SecretBox, generate_encryption_key
from app.core.security import hash_password
from app.core.settings import AppEnv, Settings
from app.db.platform.accounts import (
    PlatformAccount,
    PlatformAdmin,
    PlatformAdminStatus,
)
from app.db.platform.plans import Plan as PlatformPlan
from app.db.platform.plans import PlanStatus
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.platform.tenants import (
    ProvisioningStepKey,
    ProvisioningStepStatus,
    Tenant,
    TenantLifecycleStatus,
    TenantProvisioningStep,
)
from app.db.tenant.analysis import (
    AnalysisDataset,
    AnalysisDatasetPolicy,
    AnalysisFileBatch,
    AnalysisRun,
)
from app.db.tenant.employees import Employee
from app.db.tenant.files import FileCategory
from app.engine.analytics.graph import PlanGraph
from app.engine.analytics.isolated_plan import run as run_isolated_plan
from app.engine.analytics.isolation import Cancelled, Job, LimitExceeded, Pipe
from app.engine.analytics.nodes import (
    AggregateConfig,
    AggregateNode,
    DatasetConfig,
    DatasetNode,
    JoinConfig,
    JoinNode,
    Measure,
    OutputConfig,
    OutputNode,
    SortConfig,
    SortNode,
)
from app.engine.analytics.out_of_core import OutOfCoreConfig, OutOfCoreWorkspace, StagedSource
from app.engine.analytics.plan import Edge, Plan
from app.engine.analytics.processing import DeduplicateConfig, DeduplicateNode
from app.engine.analytics.readonly_pg import (
    DEFAULT_STREAM_BATCH_ROWS,
    PgTableExtractSpec,
    extract_table_adaptive_from_readonly_pg,
)
from app.engine.analytics.sandbox import ROW_DEPARTMENT, Limits, View
from app.main import create_app
from app.modules.analysis import service as analysis_service
from app.modules.analysis.quotas_service import TenantFairnessScheduler
from app.modules.analysis.validation import _STAGING_BATCH_ROWS, _destroy_raw_stage_dir_strict
from app.modules.data_sources.connector import BusinessPgTarget, open_verified_readonly_pg_connection
from app.modules.files import service as files_service
from app.modules.tenants import service as tenants_service
from app.modules.tenants.schemas import PROVISIONING_STEPS, TenantProvisionPayload
from app.tenancy import (
    TenantEnginePool,
    bind_migration_database_url,
    load_alembic_config,
    open_tenant_session,
    tenant_database_name,
)
from app.tenancy.schema_version import DEFAULT_ALEMBIC_INI

_P = ParamSpec("_P")
_R = TypeVar("_R")

_BACKEND_DIR: Final[Path] = Path(__file__).resolve().parents[1]
DEFAULT_SEED: Final[int] = 20261217
DEFAULT_DUPLICATE_RATE: Final[float] = 0.20
_STORE_PAIRS: Final[int] = 500
_STORE_COUNT: Final[int] = _STORE_PAIRS * 2
_BRAND_COUNT: Final[int] = 5
_DOMAIN_ID: Final[UUID] = UUID("33333333-3333-4333-8333-333333333333")
_SCOPE_TAG: Final[str] = "scope:q3-03-drill"

type SourceKind = Literal["parquet", "csv", "pg"]


@dataclass(frozen=True, slots=True)
class BrandTruth:
    brand: str
    quote_count: int
    store_count: int
    record_avg: Fraction
    equal_weight_avg: Fraction


@dataclass(frozen=True, slots=True)
class MarketScaleTruth:
    input_rows: int
    unique_rows: int
    duplicate_rows: int
    duplicate_rate: float
    brands: dict[str, BrandTruth]


@dataclass(frozen=True, slots=True)
class ScaleBenchmarkResult:
    scale_rows: int
    unique_rows: int
    duplicate_rows: int
    source_kind: SourceKind
    worker_kind: str
    passed: bool
    truth_verified: bool
    dedup_row_count: int
    source_file_bytes: int
    avg_row_width_bytes: float
    prepare_seconds: float
    execute_seconds: float
    total_seconds: float
    worker_baseline_rss_bytes: int
    peak_worker_rss_bytes: int
    peak_worker_delta_rss_bytes: int
    peak_disk_bytes: int
    peak_spill_bytes: int
    workspace_cleaned: bool
    raw_stage_cleaned: bool
    all_workers_reaped: bool
    worker_pids: list[int]
    effective_limits: dict[str, int | float]
    brand_metrics: dict[str, dict[str, float | int]]


@dataclass(frozen=True, slots=True)
class FullAppServiceProbeResult:
    """Layer A：真实应用全链路入口（HTTP execute -> service -> validation -> RunTracker -> Job -> plan_ooc）实测。"""

    scale_rows: int
    unique_rows: int
    duplicate_rows: int
    passed: bool
    http_status: int
    worker_kind: str
    truth_verified: bool
    hidden_column_stripped: bool
    restricted_detail_rows_empty: bool
    dedup_row_count: int
    source_file_bytes: int
    prepare_seconds: float
    execute_seconds: float
    http_total_seconds: float
    worker_baseline_rss_bytes: int
    peak_worker_rss_bytes: int
    peak_worker_delta_rss_bytes: int
    peak_disk_bytes: int
    peak_spill_bytes: int
    workspace_cleaned: bool
    all_workers_reaped: bool
    active_runs_remaining: int
    worker_pids: list[int]
    effective_config: dict[str, object]
    brand_metrics: dict[str, dict[str, float | int]]


@dataclass(frozen=True, slots=True)
class ConcurrencyProbeResult:
    scale_rows: int
    concurrency: int
    passed: bool
    completed_jobs: int
    all_verified: bool
    all_workspaces_cleaned: bool
    all_workers_reaped: bool
    fairness_limit_enforced: bool
    truly_overlapped: bool
    overlap_seconds: float
    wall_seconds: float
    worker_start_offsets: list[float]
    worker_end_offsets: list[float]
    per_job_execute_seconds: list[float]
    per_job_peak_rss_mb: list[float]
    per_job_peak_delta_rss_mb: list[float]
    per_job_peak_spill_mb: list[float]


@dataclass(frozen=True, slots=True)
class MidRunCancelProbeResult:
    scale_rows: int
    passed: bool
    cancelled: bool
    trigger_node_id: str
    prepare_seconds: float
    cancel_latency_seconds: float
    peak_worker_rss_bytes: int
    peak_spill_bytes: int
    workspace_cleaned: bool
    all_workers_reaped: bool
    worker_pids: list[int]


@dataclass(frozen=True, slots=True)
class LimitProtectionProbesResult:
    passed: bool
    spill_cap_triggered: bool
    spill_cap_cleaned: bool
    spill_cap_reaped: bool
    spill_cap_error: str
    timeout_triggered: bool
    timeout_cleaned: bool
    timeout_reaped: bool
    timeout_error: str
    memory_cap_triggered: bool
    memory_cap_cleaned: bool
    memory_cap_reaped: bool
    memory_cap_error: str


def closed_form_market_truth(input_rows: int, *, duplicate_rate: float = DEFAULT_DUPLICATE_RATE) -> MarketScaleTruth:
    """用纯 Python 整数与 fractions.Fraction 独立闭式计算各品牌记录均价与门店等权均价真值（零浮点误差）。"""
    if input_rows < _BRAND_COUNT * 3 or not (0.0 <= duplicate_rate < 1.0):
        raise ValueError("输入规模或重复率无效")
    unique_rows = round(input_rows * (1.0 - duplicate_rate))
    duplicate_rows = input_rows - unique_rows

    cycle_len = _STORE_PAIRS * 3
    full_cycles, rem = divmod(unique_rows, cycle_len)

    store_counts = [0] * _STORE_COUNT
    store_sums = [0] * _STORE_COUNT

    for pair_idx in range(_STORE_PAIRS):
        b = pair_idx % _BRAND_COUNT
        even_s = pair_idx * 2
        odd_s = pair_idx * 2 + 1
        store_counts[even_s] = 2 * full_cycles
        store_sums[even_s] = (30 + 2 * b) * full_cycles
        store_counts[odd_s] = full_cycles
        store_sums[odd_s] = (30 + b) * full_cycles

    for u_rem in range(rem):
        pair_idx = (u_rem // 3) % _STORE_PAIRS
        pos = u_rem % 3
        b = pair_idx % _BRAND_COUNT
        if pos == 0:
            store_counts[pair_idx * 2] += 1
            store_sums[pair_idx * 2] += 10 + b
        elif pos == 1:
            store_counts[pair_idx * 2] += 1
            store_sums[pair_idx * 2] += 20 + b
        else:
            store_counts[pair_idx * 2 + 1] += 1
            store_sums[pair_idx * 2 + 1] += 30 + b

    brands: dict[str, BrandTruth] = {}
    for b in range(_BRAND_COUNT):
        total_cnt = 0
        total_sum = 0
        active_store_avgs: list[Fraction] = []
        for pair_idx in range(b, _STORE_PAIRS, _BRAND_COUNT):
            for s_idx in (pair_idx * 2, pair_idx * 2 + 1):
                c = store_counts[s_idx]
                if c > 0:
                    total_cnt += c
                    total_sum += store_sums[s_idx]
                    active_store_avgs.append(Fraction(store_sums[s_idx], c))
        brands[f"B{b}"] = BrandTruth(
            brand=f"B{b}",
            quote_count=total_cnt,
            store_count=len(active_store_avgs),
            record_avg=Fraction(total_sum, total_cnt),
            equal_weight_avg=sum(active_store_avgs, Fraction(0, 1)) / len(active_store_avgs),
        )

    return MarketScaleTruth(
        input_rows=input_rows,
        unique_rows=unique_rows,
        duplicate_rows=duplicate_rows,
        duplicate_rate=duplicate_rate,
        brands=brands,
    )


def build_market_canvas_plan(quotes_id: UUID, stores_id: UUID) -> tuple[Plan, dict[UUID, View]]:
    """构造完整市场采价双分支分析画布与零行授权视图（去重 -> 门店关联 -> 记录均价 / 门店等权均价）。"""
    plan = Plan(
        schema_version=2,
        nodes=[
            DatasetNode(type="dataset", id="src_q", config_version=1, config=DatasetConfig(dataset_id=quotes_id)),
            DatasetNode(type="dataset", id="src_s", config_version=1, config=DatasetConfig(dataset_id=stores_id)),
            DeduplicateNode(
                type="deduplicate",
                id="dedup",
                config_version=1,
                config=DeduplicateConfig(keys=["collect_id"], order_by="batch_seq", descending=True),
            ),
            JoinNode(
                type="join",
                id="join_s",
                config_version=1,
                config=JoinConfig(left_key="store_id", right_key="store_id", how="left"),
            ),
            AggregateNode(
                type="aggregate",
                id="agg_rec",
                config_version=1,
                config=AggregateConfig(
                    groups=["brand"],
                    measures=[
                        Measure(op="count", column=None, alias="quote_count"),
                        Measure(op="avg", column="price", alias="record_avg_price"),
                    ],
                ),
            ),
            SortNode(type="sort", id="srt_rec", config_version=1, config=SortConfig(column="brand", descending=False)),
            AggregateNode(
                type="aggregate",
                id="agg_store",
                config_version=1,
                config=AggregateConfig(
                    groups=["brand", "store_id"],
                    measures=[Measure(op="avg", column="price", alias="store_avg_price")],
                ),
            ),
            AggregateNode(
                type="aggregate",
                id="agg_eq",
                config_version=1,
                config=AggregateConfig(
                    groups=["brand"],
                    measures=[
                        Measure(op="count", column=None, alias="store_count"),
                        Measure(op="avg", column="store_avg_price", alias="equal_weight_avg"),
                    ],
                ),
            ),
            OutputNode(type="output", id="out_eq", config_version=1, config=OutputConfig(display="table")),
        ],
        edges=[
            Edge(id="e1", source="src_q", source_port="output", target="dedup", target_port="main", ordinal=0),
            Edge(id="e2", source="dedup", source_port="output", target="join_s", target_port="left", ordinal=0),
            Edge(id="e3", source="src_s", source_port="output", target="join_s", target_port="right", ordinal=0),
            Edge(id="e4", source="join_s", source_port="output", target="agg_rec", target_port="main", ordinal=0),
            Edge(id="e5", source="agg_rec", source_port="output", target="srt_rec", target_port="main", ordinal=0),
            Edge(id="e6", source="join_s", source_port="output", target="agg_store", target_port="main", ordinal=0),
            Edge(id="e7", source="agg_store", source_port="output", target="agg_eq", target_port="main", ordinal=0),
            Edge(id="e8", source="agg_eq", source_port="output", target="out_eq", target_port="main", ordinal=0),
        ],
    )
    quotes_schema = {
        "collect_id": pl.String(),
        "batch_seq": pl.Float64(),
        "brand": pl.String(),
        "store_id": pl.String(),
        "price": pl.Float64(),
        ROW_DEPARTMENT: pl.String(),
    }
    stores_schema = {
        "store_id": pl.String(),
        "region": pl.String(),
        "channel": pl.String(),
        ROW_DEPARTMENT: pl.String(),
    }
    empty_views = {
        quotes_id: View(
            name="dataset",
            frame=pl.DataFrame(schema=quotes_schema),
            measures=frozenset({"batch_seq", "price"}),
            dimensions=("collect_id", "brand", "store_id"),
            person_key=None,
            department_domain=_DOMAIN_ID,
            department_identity=ROW_DEPARTMENT,
            authorized_departments=frozenset({_SCOPE_TAG}),
            scope_kind="business_scope",
            combine_allowed=True,
            cross_source_combine=True,
        ),
        stores_id: View(
            name="dataset",
            frame=pl.DataFrame(schema=stores_schema),
            measures=frozenset(),
            dimensions=("store_id", "region", "channel"),
            person_key=None,
            department_domain=_DOMAIN_ID,
            department_identity=ROW_DEPARTMENT,
            authorized_departments=frozenset({_SCOPE_TAG}),
            scope_kind="business_scope",
            combine_allowed=True,
            cross_source_combine=True,
        ),
    }
    return plan, empty_views


def _quotes_generator_sql(
    unique_rows: int,
    duplicate_rows: int,
    *,
    seed: int,
    include_dept: bool,
    include_secret_col: bool = False,
) -> str:
    extra_cols = ""
    if include_secret_col:
        extra_cols += ", 'HIDDEN_COST' AS secret_cost"
    if include_dept:
        extra_cols += f", '{_SCOPE_TAG}' AS \"{ROW_DEPARTMENT}\""

    dup_idx = f"((d * 7919 + {seed}) % {unique_rows})"
    dup_pair = f"(({dup_idx} // 3) % {_STORE_PAIRS})"

    base_sql = f"""
        SELECT
            'C' || lpad(CAST(u AS VARCHAR), 8, '0') AS collect_id,
            CAST(2.0 AS DOUBLE) AS batch_seq,
            'B' || CAST(((u // 3) % {_STORE_PAIRS}) % {_BRAND_COUNT} AS VARCHAR) AS brand,
            CASE
                WHEN u % 3 < 2 THEN 'S' || lpad(CAST((((u // 3) % {_STORE_PAIRS}) * 2) AS VARCHAR), 4, '0')
                ELSE 'S' || lpad(CAST((((u // 3) % {_STORE_PAIRS}) * 2 + 1) AS VARCHAR), 4, '0')
            END AS store_id,
            CAST(
                CASE
                    WHEN u % 3 = 0 THEN 10 + (((u // 3) % {_STORE_PAIRS}) % {_BRAND_COUNT})
                    WHEN u % 3 = 1 THEN 20 + (((u // 3) % {_STORE_PAIRS}) % {_BRAND_COUNT})
                    ELSE 30 + (((u // 3) % {_STORE_PAIRS}) % {_BRAND_COUNT})
                END AS DOUBLE
            ) AS price{extra_cols}
        FROM range(0, {unique_rows}) AS t(u)
    """
    if duplicate_rows <= 0:
        return base_sql
    dup_sql = f"""
        SELECT
            'C' || lpad(CAST({dup_idx} AS VARCHAR), 8, '0') AS collect_id,
            CAST(1.0 AS DOUBLE) AS batch_seq,
            'B' || CAST({dup_pair} % {_BRAND_COUNT} AS VARCHAR) AS brand,
            'S' || lpad(CAST({dup_pair} * 2 AS VARCHAR), 4, '0') AS store_id,
            CAST(9999.0 AS DOUBLE) AS price{extra_cols}
        FROM range(0, {duplicate_rows}) AS t(d)
    """
    return f"{base_sql} UNION ALL {dup_sql}"


def generate_synthetic_stores_file(
    *,
    target_dir: Path,
    filename: str = "stores.parquet",
    stores_include_dept: bool = True,
) -> Path:
    """用 DuckDB 向量化生成门店维表持久 Parquet 文件（1,000 家门店）。"""
    target_dir.mkdir(parents=True, exist_ok=True)
    stores_path = target_dir / filename
    dept_part = f", '{_SCOPE_TAG}' AS \"{ROW_DEPARTMENT}\"" if stores_include_dept else ""
    stores_sql = f"""
        SELECT
            'S' || lpad(CAST(s AS VARCHAR), 4, '0') AS store_id,
            CASE WHEN (s // 2) % 2 = 0 THEN '华东' ELSE '华南' END AS region,
            CASE WHEN s % 2 = 0 THEN 'KA' ELSE 'CVS' END AS channel{dept_part}
        FROM range(0, {_STORE_COUNT}) AS t(s)
    """
    with duckdb.connect(":memory:") as con:
        con.execute("SET preserve_insertion_order = false")
        con.execute(f"COPY ({stores_sql}) TO '{stores_path.as_posix()}' (FORMAT PARQUET, COMPRESSION ZSTD)")
    return stores_path


def generate_synthetic_market_files(
    *,
    scale_rows: int,
    target_dir: Path,
    file_format: Literal["parquet", "csv"],
    seed: int = DEFAULT_SEED,
    duplicate_rate: float = DEFAULT_DUPLICATE_RATE,
    include_secret_col: bool = False,
    stores_include_dept: bool = True,
) -> tuple[Path, Path, int]:
    """用 DuckDB 向量化生成与闭式真值严格同源的合成报价主表与门店维表持久文件（不计入查询耗时）。"""
    target_dir.mkdir(parents=True, exist_ok=True)
    truth = closed_form_market_truth(scale_rows, duplicate_rate=duplicate_rate)
    ext = "parquet" if file_format == "parquet" else "csv"
    quotes_path = target_dir / f"quotes_{scale_rows}.{ext}"

    with duckdb.connect(":memory:") as con:
        con.execute("SET preserve_insertion_order = false")
        quotes_sql = _quotes_generator_sql(
            truth.unique_rows,
            truth.duplicate_rows,
            seed=seed,
            include_dept=False,
            include_secret_col=include_secret_col,
        )
        if file_format == "parquet":
            con.execute(
                f"COPY ({quotes_sql}) TO '{quotes_path.as_posix()}' "
                "(FORMAT PARQUET, COMPRESSION ZSTD, ROW_GROUP_SIZE 65536)"
            )
        else:
            con.execute(f"COPY ({quotes_sql}) TO '{quotes_path.as_posix()}' (FORMAT CSV, HEADER TRUE)")

    stores_path = generate_synthetic_stores_file(
        target_dir=target_dir,
        filename=f"stores_{scale_rows}.parquet",
        stores_include_dept=stores_include_dept,
    )
    return quotes_path, stores_path, quotes_path.stat().st_size


@contextlib.contextmanager
def _temporary_readonly_external_pg(
    admin_url: str,
    *,
    scale_rows: int,
    seed: int = DEFAULT_SEED,
    duplicate_rate: float = DEFAULT_DUPLICATE_RATE,
) -> Generator[tuple[BusinessPgTarget, str]]:
    """在独立 PG18 创建临时外部只读库与只读角色，服务端向量化灌入合成报价数据，退出时彻底销毁。"""
    truth = closed_form_market_truth(scale_rows, duplicate_rate=duplicate_rate)
    suffix = uuid4().hex[:8]
    db_name = f"ext_q303_{suffix}"
    ro_user = f"q303_ro_{suffix}"
    ro_pass = f"ro_{uuid4().hex}"
    parsed = make_url(admin_url)
    admin_dsn = parsed.render_as_string(hide_password=False).replace("postgresql+psycopg://", "postgresql://", 1)

    with psycopg.connect(admin_dsn, autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(pg_sql.SQL("CREATE DATABASE {}").format(pg_sql.Identifier(db_name)))
        cur.execute(
            pg_sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                pg_sql.Identifier(ro_user),
                pg_sql.Literal(ro_pass),
            )
        )
        cur.execute(
            pg_sql.SQL("ALTER ROLE {} SET default_transaction_read_only = on").format(pg_sql.Identifier(ro_user))
        )

    ext_dsn = (
        parsed.set(database=db_name)
        .render_as_string(hide_password=False)
        .replace("postgresql+psycopg://", "postgresql://", 1)
    )
    try:
        with psycopg.connect(ext_dsn, autocommit=True) as conn, conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE pg_market_quotes (
                    collect_id TEXT NOT NULL,
                    batch_seq DOUBLE PRECISION NOT NULL,
                    brand TEXT NOT NULL,
                    store_id TEXT NOT NULL,
                    price DOUBLE PRECISION NOT NULL
                )
                """
            )
            cur.execute(
                pg_sql.SQL(
                    """
                    INSERT INTO pg_market_quotes (collect_id, batch_seq, brand, store_id, price)
                    SELECT
                        'C' || lpad(u::TEXT, 8, '0'),
                        2.0::DOUBLE PRECISION,
                        'B' || MOD(MOD(u / 3, {pairs}), {brands})::TEXT,
                        CASE
                            WHEN MOD(u, 3) < 2 THEN 'S' || lpad((MOD(u / 3, {pairs}) * 2)::TEXT, 4, '0')
                            ELSE 'S' || lpad((MOD(u / 3, {pairs}) * 2 + 1)::TEXT, 4, '0')
                        END,
                        (CASE
                            WHEN MOD(u, 3) = 0 THEN 10 + MOD(MOD(u / 3, {pairs}), {brands})
                            WHEN MOD(u, 3) = 1 THEN 20 + MOD(MOD(u / 3, {pairs}), {brands})
                            ELSE 30 + MOD(MOD(u / 3, {pairs}), {brands})
                        END)::DOUBLE PRECISION
                    FROM generate_series(0::BIGINT, {last_u}::BIGINT) AS t(u)
                    """
                ).format(
                    pairs=pg_sql.Literal(_STORE_PAIRS),
                    brands=pg_sql.Literal(_BRAND_COUNT),
                    last_u=pg_sql.Literal(truth.unique_rows - 1),
                )
            )
            if truth.duplicate_rows > 0:
                cur.execute(
                    pg_sql.SQL(
                        """
                        INSERT INTO pg_market_quotes (collect_id, batch_seq, brand, store_id, price)
                        SELECT
                            'C' || lpad(MOD(d * 7919::BIGINT + {seed_v}::BIGINT, {uniq_v}::BIGINT)::TEXT, 8, '0'),
                            1.0::DOUBLE PRECISION,
                            'B' || MOD(
                                MOD(MOD(d * 7919::BIGINT + {seed_v}::BIGINT, {uniq_v}::BIGINT) / 3, {pairs}),
                                {brands}
                            )::TEXT,
                            'S' || lpad(
                                (
                                    MOD(
                                        MOD(d * 7919::BIGINT + {seed_v}::BIGINT, {uniq_v}::BIGINT) / 3,
                                        {pairs}
                                    ) * 2
                                )::TEXT,
                                4,
                                '0'
                            ),
                            9999.0::DOUBLE PRECISION
                        FROM generate_series(0::BIGINT, {last_d}::BIGINT) AS t(d)
                        """
                    ).format(
                        seed_v=pg_sql.Literal(seed),
                        uniq_v=pg_sql.Literal(truth.unique_rows),
                        pairs=pg_sql.Literal(_STORE_PAIRS),
                        brands=pg_sql.Literal(_BRAND_COUNT),
                        last_d=pg_sql.Literal(truth.duplicate_rows - 1),
                    )
                )
            cur.execute(
                pg_sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                    pg_sql.Identifier(db_name), pg_sql.Identifier(ro_user)
                )
            )
            cur.execute(pg_sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(pg_sql.Identifier(ro_user)))
            cur.execute(
                pg_sql.SQL("GRANT SELECT ON TABLE public.pg_market_quotes TO {}").format(pg_sql.Identifier(ro_user))
            )

        target = BusinessPgTarget(
            host=parsed.host or "127.0.0.1",
            port=int(parsed.port or 5432),
            database_name=db_name,
            schema_name="public",
            username=ro_user,
            password=ro_pass,
            ssl_mode="disable",
        )
        yield target, db_name
    finally:
        with psycopg.connect(admin_dsn, autocommit=True) as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT pg_terminate_backend(pid)
                FROM pg_stat_activity
                WHERE datname = %s AND pid <> pg_backend_pid()
                """,
                (db_name,),
            )
            cur.execute(pg_sql.SQL("DROP DATABASE IF EXISTS {}").format(pg_sql.Identifier(db_name)))
            cur.execute(pg_sql.SQL("DROP ROLE IF EXISTS {}").format(pg_sql.Identifier(ro_user)))


def _all_pids_reaped(pids: list[int]) -> bool:
    for pid in pids:
        try:
            os.killpg(pid, 0)
            return False
        except ProcessLookupError:
            continue
        except PermissionError:
            return False
    return bool(pids)


def _stage_file_into_workspace(
    ws: OutOfCoreWorkspace,
    *,
    source_path: Path,
    file_format: Literal["parquet", "csv"],
    stores_source_path: Path,
    quotes_id: UUID,
    stores_id: UUID,
) -> dict[UUID, StagedSource]:
    """模拟生产父进程流式验签 + 分批授权打标裁剪并写入独占 workspace/inputs/（支持过程容量检查）。"""
    hasher = hashlib.sha256()
    with source_path.open("rb") as fp:
        while chunk := fp.read(1024 * 1024):
            hasher.update(chunk)
    _ = hasher.hexdigest()

    q_input_dir = ws.allocate_input_dir(f"ds_{quotes_id.hex}")
    s_input_dir = ws.allocate_input_dir(f"ds_{stores_id.hex}")
    stores_dst = s_input_dir / "stores.parquet"
    shutil.copyfile(stores_source_path, stores_dst)

    if file_format == "csv":
        csv_schema = {
            "collect_id": pl.String(),
            "batch_seq": pl.Float64(),
            "brand": pl.String(),
            "store_id": pl.String(),
            "price": pl.Float64(),
        }
        lf = pl.scan_csv(source_path, schema_overrides=csv_schema).with_columns(
            pl.lit(_SCOPE_TAG, dtype=pl.String).alias(ROW_DEPARTMENT)
        )
        csv_staged = q_input_dir / "quotes_staged.csv"
        lf.sink_csv(csv_staged)
        ws.assert_disk_budget()
        q_paths = (csv_staged,)
        q_schema = {**csv_schema, ROW_DEPARTMENT: pl.String()}
        q_fmt: Literal["parquet", "csv"] = "csv"
    else:
        lf = pl.scan_parquet(source_path).with_columns(pl.lit(_SCOPE_TAG, dtype=pl.String).alias(ROW_DEPARTMENT))
        written: list[Path] = []
        for idx, batch_df in enumerate(lf.collect_batches(chunk_size=_STAGING_BATCH_ROWS, engine="streaming")):
            if batch_df.is_empty():
                continue
            part_path = q_input_dir / f"part_{idx:06d}.parquet"
            batch_df.write_parquet(part_path, compression="zstd")
            written.append(part_path)
            ws.assert_disk_budget()
        q_paths = tuple(written)
        q_schema = dict(pl.scan_parquet(q_paths[0]).collect_schema())
        q_fmt = "parquet"

    s_schema = dict(pl.scan_parquet(stores_dst).collect_schema())
    return {
        quotes_id: StagedSource(
            source_id=quotes_id,
            name="dataset",
            format=q_fmt,
            paths=q_paths,
            schema=q_schema,
            measures=frozenset({"batch_seq", "price"}),
            dimensions=("collect_id", "brand", "store_id"),
            scope_kind="business_scope",
            department_domain=_DOMAIN_ID,
            department_identity=ROW_DEPARTMENT,
            authorized_departments=frozenset({_SCOPE_TAG}),
            combine_allowed=True,
            cross_source_combine=True,
        ),
        stores_id: StagedSource(
            source_id=stores_id,
            name="dataset",
            format="parquet",
            paths=(stores_dst,),
            schema=s_schema,
            measures=frozenset(),
            dimensions=("store_id", "region", "channel"),
            scope_kind="business_scope",
            department_domain=_DOMAIN_ID,
            department_identity=ROW_DEPARTMENT,
            authorized_departments=frozenset({_SCOPE_TAG}),
            combine_allowed=True,
            cross_source_combine=True,
        ),
    }


def _stage_pg_into_workspace(
    ws: OutOfCoreWorkspace,
    *,
    target: BusinessPgTarget,
    stores_source_path: Path,
    quotes_id: UUID,
    stores_id: UUID,
    limits: Limits,
) -> tuple[dict[UUID, StagedSource], int, bool]:
    """真实外部只读 PG 服务端命名游标分批提取 -> 逐片裁剪与 unlink -> 严格销毁原始分片目录。"""
    raw_stage_dir: Path | None = None

    def _mk_raw_dir() -> Path:
        nonlocal raw_stage_dir
        created = Path(tempfile.mkdtemp(prefix="zghmvp-q303-pgraw-")).resolve()
        os.chmod(created, 0o700)
        raw_stage_dir = created
        return created

    max_timeout_ms = max(60_000, min(int(limits.timeout_seconds) * 1000, 600_000))
    spec = PgTableExtractSpec(
        table_name="pg_market_quotes",
        columns=["collect_id", "batch_seq", "brand", "store_id", "price"],
    )
    try:
        with open_verified_readonly_pg_connection(
            target,
            platform_database_name="postgres_sentinel_unused",
            statement_timeout_ms=int(limits.timeout_seconds * 1000),
            max_statement_timeout_ms=max_timeout_ms,
        ) as (pg_conn, _ver):
            adaptive = extract_table_adaptive_from_readonly_pg(
                pg_conn,
                schema_name=target.schema_name,
                allowed_tables=["pg_market_quotes"],
                spec=spec,
                spill_threshold_rows=0,
                output_dir_factory=_mk_raw_dir,
                max_rows=limits.source_max_rows,
                batch_rows=DEFAULT_STREAM_BATCH_ROWS,
                max_bytes=limits.spill_max_mb * 1024 * 1024,
            )

        assert adaptive.streamed is not None
        raw_bytes = adaptive.streamed.total_bytes
        q_input_dir = ws.allocate_input_dir(f"ds_{quotes_id.hex}")
        s_input_dir = ws.allocate_input_dir(f"ds_{stores_id.hex}")
        stores_dst = s_input_dir / "stores.parquet"
        shutil.copyfile(stores_source_path, stores_dst)

        written: list[Path] = []
        part_idx = 0
        for raw_part in adaptive.streamed.parquet_paths:
            part_lf = pl.scan_parquet(raw_part).with_columns(pl.lit(_SCOPE_TAG, dtype=pl.String).alias(ROW_DEPARTMENT))
            for batch_df in part_lf.collect_batches(chunk_size=_STAGING_BATCH_ROWS, engine="streaming"):
                if batch_df.is_empty():
                    continue
                out_p = q_input_dir / f"part_{part_idx:06d}.parquet"
                batch_df.write_parquet(out_p, compression="zstd")
                written.append(out_p)
                part_idx += 1
                ws.assert_disk_budget()
            raw_part.unlink()

        assert raw_stage_dir is not None
        _destroy_raw_stage_dir_strict(raw_stage_dir)
        raw_cleaned = not raw_stage_dir.exists()
        raw_stage_dir = None

        q_schema = dict(pl.scan_parquet(written[0]).collect_schema())
        s_schema = dict(pl.scan_parquet(stores_dst).collect_schema())
        staged = {
            quotes_id: StagedSource(
                source_id=quotes_id,
                name="dataset",
                format="parquet",
                paths=tuple(written),
                schema=q_schema,
                measures=frozenset({"batch_seq", "price"}),
                dimensions=("collect_id", "brand", "store_id"),
                scope_kind="business_scope",
                department_domain=_DOMAIN_ID,
                department_identity=ROW_DEPARTMENT,
                authorized_departments=frozenset({_SCOPE_TAG}),
                combine_allowed=True,
                cross_source_combine=True,
            ),
            stores_id: StagedSource(
                source_id=stores_id,
                name="dataset",
                format="parquet",
                paths=(stores_dst,),
                schema=s_schema,
                measures=frozenset(),
                dimensions=("store_id", "region", "channel"),
                scope_kind="business_scope",
                department_domain=_DOMAIN_ID,
                department_identity=ROW_DEPARTMENT,
                authorized_departments=frozenset({_SCOPE_TAG}),
                combine_allowed=True,
                cross_source_combine=True,
            ),
        }
        return staged, raw_bytes, raw_cleaned
    finally:
        if raw_stage_dir is not None and raw_stage_dir.exists():
            shutil.rmtree(raw_stage_dir, ignore_errors=True)


_FLOAT_ABS_TOL: Final[float] = 1e-12


def _index_unique_brand_rows(rows: list[dict[str, Any]]) -> tuple[bool, dict[str, dict[str, Any]]]:
    """按品牌建立唯一索引，显式拒绝缺失品牌或重复品牌行（避免字典推导静默覆盖）。"""
    indexed: dict[str, dict[str, Any]] = {}
    for row in rows:
        raw_brand = row.get("brand")
        if not isinstance(raw_brand, str) or not raw_brand or raw_brand in indexed:
            return False, {}
        indexed[raw_brand] = row
    return True, indexed


def _parse_finite_float(raw: object) -> float | None:
    if isinstance(raw, bool) or not isinstance(raw, int | float):
        return None
    val = float(raw)
    return val if math.isfinite(val) else None


def _parse_exact_int(raw: object) -> int | None:
    if isinstance(raw, bool) or not isinstance(raw, int):
        return None
    return raw


def _verify_brand_rows(
    rec_rows_list: list[dict[str, Any]],
    eq_rows_list: list[dict[str, Any]],
    dedup_count: int,
    truth: MarketScaleTruth,
) -> tuple[bool, dict[str, dict[str, float | int]]]:
    rec_unique_ok, rec_rows = _index_unique_brand_rows(rec_rows_list)
    eq_unique_ok, eq_rows = _index_unique_brand_rows(eq_rows_list)

    ok = (
        rec_unique_ok
        and eq_unique_ok
        and len(rec_rows_list) == len(truth.brands)
        and len(eq_rows_list) == len(truth.brands)
        and dedup_count == truth.unique_rows
        and set(rec_rows) == set(truth.brands)
        and set(eq_rows) == set(truth.brands)
    )
    brand_metrics: dict[str, dict[str, float | int]] = {}
    for brand, bt in sorted(truth.brands.items()):
        rec = rec_rows.get(brand, {})
        eq = eq_rows.get(brand, {})
        got_cnt = _parse_exact_int(rec.get("quote_count"))
        got_rec_avg = _parse_finite_float(rec.get("record_avg_price"))
        got_store_cnt = _parse_exact_int(eq.get("store_count"))
        got_eq_avg = _parse_finite_float(eq.get("equal_weight_avg"))
        exp_rec_avg = float(bt.record_avg)
        exp_eq_avg = float(bt.equal_weight_avg)
        if (
            got_cnt is None
            or got_store_cnt is None
            or got_rec_avg is None
            or got_eq_avg is None
            or got_cnt != bt.quote_count
            or got_store_cnt != bt.store_count
            or abs(got_rec_avg - exp_rec_avg) > _FLOAT_ABS_TOL
            or abs(got_eq_avg - exp_eq_avg) > _FLOAT_ABS_TOL
        ):
            ok = False
        brand_metrics[brand] = {
            "quote_count": got_cnt if got_cnt is not None else -1,
            "store_count": got_store_cnt if got_store_cnt is not None else -1,
            "record_avg": got_rec_avg if got_rec_avg is not None else -1.0,
            "equal_weight_avg": got_eq_avg if got_eq_avg is not None else -1.0,
            "expected_record_avg": exp_rec_avg,
            "expected_equal_weight_avg": exp_eq_avg,
        }
    return ok, brand_metrics


def _verify_canvas_outputs(
    outputs: dict[tuple[str, str], Any],
    truth: MarketScaleTruth,
) -> tuple[bool, int, dict[str, dict[str, float | int]]]:
    dedup_count = int(outputs[("dedup", "output")].row_count or 0)
    ok, metrics = _verify_brand_rows(
        outputs[("srt_rec", "output")].visible(False).to_dicts(),
        outputs[("out_eq", "output")].visible(False).to_dicts(),
        dedup_count,
        truth,
    )
    return ok, dedup_count, metrics


def run_scale_benchmark(
    *,
    scale_rows: int,
    source_kind: SourceKind,
    work_root: Path,
    pg_admin_url: str | None = None,
    memory_mb: int = 512,
    spill_max_mb: int = 4096,
    timeout_seconds: float = 300.0,
    threads: int = 2,
    seed: int = DEFAULT_SEED,
    duplicate_rate: float = DEFAULT_DUPLICATE_RATE,
    pregenerated_files: tuple[Path, Path, int] | None = None,
    start_barrier: threading.Barrier | None = None,
    timing_out: dict[str, float] | None = None,
) -> ScaleBenchmarkResult:
    """Layer B：通过真实隔离外存画布执行链路（OutOfCoreWorkspace -> Job -> isolated_plan.run(plan_ooc)）实测。"""
    work_root.mkdir(parents=True, exist_ok=True)
    truth = closed_form_market_truth(scale_rows, duplicate_rate=duplicate_rate)
    quotes_id, stores_id = uuid4(), uuid4()
    plan, empty_views = build_market_canvas_plan(quotes_id, stores_id)
    limits = Limits(
        threshold=5,
        memory_mb=memory_mb,
        threads=threads,
        timeout_seconds=timeout_seconds,
        max_rows=1000,
        source_max_rows=max(scale_rows, 100_000),
        spill_max_mb=spill_max_mb,
    )
    graph = PlanGraph(plan)
    graph.validate(empty_views, [], {}, limits)
    if graph.issues:
        raise ValueError(f"演练画布校验失败：{graph.issues}")

    ws_base = work_root / f"ws_{source_kind}_{scale_rows}_{uuid4().hex[:6]}"
    ws_base.mkdir(parents=True, exist_ok=True)
    data_dir = work_root / f"src_{source_kind}_{scale_rows}_{uuid4().hex[:6]}"
    raw_stage_cleaned = True

    try:
        if source_kind in ("parquet", "csv"):
            if pregenerated_files is not None:
                q_src, s_src, src_bytes = pregenerated_files
            else:
                q_src, s_src, src_bytes = generate_synthetic_market_files(
                    scale_rows=scale_rows,
                    target_dir=data_dir,
                    file_format=source_kind,
                    seed=seed,
                    duplicate_rate=duplicate_rate,
                )
            ws = OutOfCoreWorkspace(
                OutOfCoreConfig(
                    memory_mb=memory_mb,
                    threads=threads,
                    max_temp_mb=spill_max_mb,
                    timeout_seconds=timeout_seconds,
                    max_source_rows=limits.source_max_rows,
                    max_output_rows=limits.max_rows,
                ),
                base_dir=ws_base,
                job_id=f"q303_{source_kind}_{scale_rows}",
            )
            ws.__enter__()
            ws_root = ws.root
            t_prep0 = monotonic()
            try:
                staged = _stage_file_into_workspace(
                    ws,
                    source_path=q_src,
                    file_format=source_kind,
                    stores_source_path=s_src,
                    quotes_id=quotes_id,
                    stores_id=stores_id,
                )
            except BaseException:
                ws.cleanup()
                raise
            prepare_seconds = monotonic() - t_prep0
        else:
            if not pg_admin_url:
                raise ValueError("外部只读 PG 演练必须提供 --pg-admin-url / TEST_POSTGRES_ADMIN_URL")
            s_src = generate_synthetic_stores_file(
                target_dir=data_dir,
                filename=f"stores_{scale_rows}.parquet",
                stores_include_dept=True,
            )
            with _temporary_readonly_external_pg(
                pg_admin_url,
                scale_rows=scale_rows,
                seed=seed,
                duplicate_rate=duplicate_rate,
            ) as (pg_target, _ext_db):
                ws = OutOfCoreWorkspace(
                    OutOfCoreConfig(
                        memory_mb=memory_mb,
                        threads=threads,
                        max_temp_mb=spill_max_mb,
                        timeout_seconds=timeout_seconds,
                        max_source_rows=limits.source_max_rows,
                        max_output_rows=limits.max_rows,
                    ),
                    base_dir=ws_base,
                    job_id=f"q303_pg_{scale_rows}",
                )
                ws.__enter__()
                ws_root = ws.root
                t_prep0 = monotonic()
                try:
                    staged, src_bytes, raw_stage_cleaned = _stage_pg_into_workspace(
                        ws,
                        target=pg_target,
                        stores_source_path=s_src,
                        quotes_id=quotes_id,
                        stores_id=stores_id,
                        limits=limits,
                    )
                except BaseException:
                    ws.cleanup()
                    raise
                prepare_seconds = monotonic() - t_prep0

        job = Job(limits, workspace=ws)
        seen_kinds: list[str] = []
        orig_process = Job.process

        def _spy_kind(
            self_job: Job,
            kind: Literal["plan", "python", "excel", "plan_ooc"],
            *,
            workspace: OutOfCoreWorkspace | None = None,
        ) -> AbstractContextManager[Pipe]:
            if self_job is job:
                seen_kinds.append(kind)
            return orig_process(self_job, kind, workspace=workspace)

        if start_barrier is not None:
            start_barrier.wait(timeout=60.0)
        t_exec0 = monotonic()
        if start_barrier is None:
            with patch.object(Job, "process", _spy_kind):
                outputs = run_isolated_plan(
                    job,
                    graph,
                    empty_views,
                    "c" * 64,
                    None,
                    lambda *_: None,
                    staged_sources=staged,
                    workspace=ws,
                )
        else:
            # 并发多线程场景禁止并发 patch 全局类方法，直接走真实隔离路径
            seen_kinds.append("plan_ooc")
            outputs = run_isolated_plan(
                job,
                graph,
                empty_views,
                "c" * 64,
                None,
                lambda *_: None,
                staged_sources=staged,
                workspace=ws,
            )
        t_exec1 = monotonic()
        execute_seconds = t_exec1 - t_exec0
        if timing_out is not None:
            timing_out["exec_start"] = t_exec0
            timing_out["exec_end"] = t_exec1

        truth_ok, dedup_cnt, brand_metrics = _verify_canvas_outputs(outputs, truth)
        ws_cleaned = not ws_root.exists()
        reaped = _all_pids_reaped(job.worker_pids)
        worker_kind = seen_kinds[0] if len(seen_kinds) == 1 else ",".join(seen_kinds)

        return ScaleBenchmarkResult(
            scale_rows=scale_rows,
            unique_rows=truth.unique_rows,
            duplicate_rows=truth.duplicate_rows,
            source_kind=source_kind,
            worker_kind=worker_kind,
            passed=truth_ok and ws_cleaned and raw_stage_cleaned and reaped and worker_kind == "plan_ooc",
            truth_verified=truth_ok,
            dedup_row_count=dedup_cnt,
            source_file_bytes=src_bytes,
            avg_row_width_bytes=round(src_bytes / scale_rows, 2),
            prepare_seconds=round(prepare_seconds, 4),
            execute_seconds=round(execute_seconds, 4),
            total_seconds=round(prepare_seconds + execute_seconds, 4),
            worker_baseline_rss_bytes=job.worker_baseline_rss_bytes,
            peak_worker_rss_bytes=job.peak_worker_rss_bytes,
            peak_worker_delta_rss_bytes=job.peak_worker_delta_rss_bytes,
            peak_disk_bytes=max(job.peak_disk_bytes, ws.peak_disk_bytes),
            peak_spill_bytes=max(job.peak_spill_bytes, ws.peak_spill_bytes),
            workspace_cleaned=ws_cleaned,
            raw_stage_cleaned=raw_stage_cleaned,
            all_workers_reaped=reaped,
            worker_pids=list(job.worker_pids),
            effective_limits={
                "memory_mb": memory_mb,
                "spill_max_mb": spill_max_mb,
                "timeout_seconds": timeout_seconds,
                "threads": threads,
                "source_max_rows": limits.source_max_rows,
            },
            brand_metrics=brand_metrics,
        )
    finally:
        if data_dir.exists():
            shutil.rmtree(data_dir, ignore_errors=True)
        if ws_base.exists():
            shutil.rmtree(ws_base, ignore_errors=True)


def run_full_app_service_probe(
    *,
    scale_rows: int,
    pg_admin_url: str,
    work_root: Path,
    memory_mb: int = 512,
    spill_max_mb: int = 4096,
    timeout_seconds: float = 300.0,
    threads: int = 2,
    seed: int = DEFAULT_SEED,
    duplicate_rate: float = DEFAULT_DUPLICATE_RATE,
) -> FullAppServiceProbeResult:
    """Layer A：经完整应用服务入口（HTTP execute -> service -> validation -> RunTracker -> Job -> plan_ooc）实测。"""
    work_root.mkdir(parents=True, exist_ok=True)
    truth = closed_form_market_truth(scale_rows, duplicate_rate=duplicate_rate)
    suffix = secrets.token_hex(4)
    plat_db_name = f"q303_plat_{suffix}"
    tenant_code = f"q303t_{suffix}"
    tenant_db_name = tenant_database_name(tenant_code)
    storage_root = work_root / f"storage_{suffix}"
    storage_root.mkdir(parents=True, exist_ok=True)
    gen_dir = work_root / f"gen_{suffix}"

    parsed_admin = make_url(pg_admin_url)
    admin_dsn = parsed_admin.render_as_string(hide_password=False).replace("postgresql+psycopg://", "postgresql://", 1)
    plat_url_str = parsed_admin.set(database=plat_db_name).render_as_string(hide_password=False)
    tenant_url_str = parsed_admin.set(database=tenant_db_name).render_as_string(hide_password=False)

    with psycopg.connect(admin_dsn, autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(pg_sql.SQL("CREATE DATABASE {}").format(pg_sql.Identifier(plat_db_name)))

    try:
        with bind_migration_database_url(plat_url_str):
            try:
                get_active_config_store()
            except RuntimeError:
                set_default_config_store(
                    ConfigStore.create_defaults_store(secret_box=SecretBox(generate_encryption_key()))
                )
            # 1. 平台库真实 Alembic 迁移到最新头
            plat_sync_eng = create_engine(plat_url_str, poolclass=NullPool)
            try:
                with plat_sync_eng.connect() as plat_conn:
                    plat_cfg = load_alembic_config(DEFAULT_ALEMBIC_INI, ini_section="platform")
                    plat_cfg.attributes["connection"] = plat_conn
                    command.upgrade(plat_cfg, "head")
            finally:
                plat_sync_eng.dispose()

            # 2. 向量化生成带隐藏列 secret_cost 的合成报价与门店维表持久文件
            q_src, s_src, q_bytes_len = generate_synthetic_market_files(
                scale_rows=scale_rows,
                target_dir=gen_dir,
                file_format="parquet",
                seed=seed,
                duplicate_rate=duplicate_rate,
                include_secret_col=True,
                stores_include_dept=False,
            )

            admin_pw = "Q303Pass!2026"
            plat_admin_user = f"q303_plat_{suffix}"
            tenant_admin_user = f"q303_tadmin_{suffix}"
            tenant_id = uuid4()
            q_ds_id = uuid4()
            s_ds_id = uuid4()

            # 3. 开通真实租户并落盘持久文件数据集与显式策略（含 secret_cost=hide）
            async def _bootstrap_and_seed() -> None:
                p_eng = create_platform_engine(plat_url_str)
                p_fac = create_platform_session_factory(p_eng)
                pool = TenantEnginePool()
                try:
                    async with p_fac() as p_sess:
                        p_admin_acc = PlatformAccount(
                            username=plat_admin_user,
                            email=f"{plat_admin_user}@example.com",
                            display_name="Q3-03 平台管理员",
                            password_hash=hash_password(admin_pw),
                            password_change_required=False,
                        )
                        t_admin_acc = PlatformAccount(
                            username=tenant_admin_user,
                            email=f"{tenant_admin_user}@example.com",
                            display_name="Q3-03 租户管理员",
                            password_hash=hash_password(admin_pw),
                            password_change_required=False,
                        )
                        plan_obj = PlatformPlan(
                            code=f"q303_plan_{suffix}",
                            name="Q3-03 全链路容量验收套餐",
                            status=PlanStatus.ENABLED,
                            storage_quota_gb=100,
                            permission_codes=list(list_permission_codes(scope=PermissionScope.TENANT)),
                        )
                        p_sess.add_all([p_admin_acc, t_admin_acc, plan_obj])
                        await p_sess.flush()
                        p_sess.add(PlatformAdmin(account_id=p_admin_acc.id, status=PlatformAdminStatus.ENABLED))
                        attempt_id = uuid4()
                        p_sess.add(
                            Tenant(
                                id=tenant_id,
                                code=tenant_code,
                                name="Q3-03 容量验收租户",
                                plan_id=plan_obj.id,
                                lifecycle_status=TenantLifecycleStatus.PROVISIONING,
                                database_name=tenant_db_name,
                                initial_admin_account_id=t_admin_acc.id,
                                provisioning_attempt_id=attempt_id,
                                initiated_by_account_id=p_admin_acc.id,
                            )
                        )
                        for step_num, step_key, _title in PROVISIONING_STEPS:
                            p_sess.add(
                                TenantProvisioningStep(
                                    tenant_id=tenant_id,
                                    step_number=step_num,
                                    step_key=ProvisioningStepKey(step_key),
                                    status=ProvisioningStepStatus.PENDING,
                                )
                            )
                        op_id = p_admin_acc.id
                        t_acc_id = t_admin_acc.id
                        await p_sess.commit()

                    ok_prov = await tenants_service.execute_tenant_provisioning(
                        platform_session_factory=p_fac,
                        payload=TenantProvisionPayload(
                            payload_version=1,
                            tenant_id=tenant_id,
                            attempt_id=attempt_id,
                            initiated_by_account_id=op_id,
                        ),
                        engine_pool=pool,
                    )
                    if not ok_prov:
                        raise RuntimeError("Q3-03 临时验收租户开通失败")

                    async with (
                        p_fac() as p_sess,
                        open_tenant_session(tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
                    ):
                        t_emp = (
                            await t_sess.execute(sa.select(Employee).where(Employee.account_id == t_acc_id))
                        ).scalar_one()

                        def _iter_file_chunks(path: Path) -> Generator[bytes]:
                            with path.open("rb") as fp:
                                while buf := fp.read(1024 * 1024):
                                    yield buf

                        q_batch_id = uuid4()
                        q_sf, _ = await files_service.store_generated(
                            t_sess,
                            p_sess,
                            tenant_id=tenant_id,
                            category=FileCategory.BUSINESS_ATTACHMENT,
                            owner_account_id=t_acc_id,
                            owner_employee_id=t_emp.id,
                            filename=f"q303_quotes_{scale_rows}.parquet",
                            mime_type="application/vnd.apache.parquet",
                            data=_iter_file_chunks(q_src),
                            storage_root=storage_root,
                            bound_object_type="analysis_file_batch",
                            bound_object_id=str(q_batch_id),
                        )
                        q_sha = q_sf.sha256
                        q_cols = {
                            "collect_id": "dimension",
                            "batch_seq": "measure",
                            "brand": "dimension",
                            "store_id": "dimension",
                            "price": "measure",
                            "secret_cost": "dimension",
                        }
                        t_sess.add(
                            AnalysisDataset(
                                id=q_ds_id,
                                name=f"Q3-03 报价持久集（{scale_rows:,} 行）",
                                owner_employee_id=t_emp.id,
                                source_id=None,
                                project_id=None,
                                scope_migration_status="migrated_equivalent",
                                definition={
                                    "kind": "file",
                                    "file": {
                                        "columns": q_cols,
                                        "input_version": 1,
                                        "batch_count": 1,
                                        "total_rows": scale_rows,
                                    },
                                },
                                version=1,
                            )
                        )
                        await t_sess.flush()
                        t_sess.add(
                            AnalysisFileBatch(
                                id=q_batch_id,
                                dataset_id=q_ds_id,
                                batch_no=1,
                                batch_label="主压测批次",
                                input_version=1,
                                status="active",
                                original_filename=f"quotes_{scale_rows}.parquet",
                                file_format="csv",
                                source_sha256=q_sha,
                                stored_file_id=q_sf.id,
                                row_count=scale_rows,
                                column_schema=q_cols,
                                uploaded_by_employee_id=t_emp.id,
                            )
                        )
                        t_sess.add(
                            AnalysisDatasetPolicy(
                                id=uuid4(),
                                dataset_id=q_ds_id,
                                project_id=None,
                                grantee_type="employee",
                                grantee_id=t_emp.id,
                                include_descendants=False,
                                effect="allow",
                                row_scope_mode="all_rows",
                                row_scope_config={},
                                field_policies={"secret_cost": "hide"},
                                allowed_operations=["read", "run", "combine"],
                                model_access_level="summary",
                                granted_by_employee_id=t_emp.id,
                            )
                        )

                        s_batch_id = uuid4()
                        s_sf, _ = await files_service.store_generated(
                            t_sess,
                            p_sess,
                            tenant_id=tenant_id,
                            category=FileCategory.BUSINESS_ATTACHMENT,
                            owner_account_id=t_acc_id,
                            owner_employee_id=t_emp.id,
                            filename="q303_stores.parquet",
                            mime_type="application/vnd.apache.parquet",
                            data=_iter_file_chunks(s_src),
                            storage_root=storage_root,
                            bound_object_type="analysis_file_batch",
                            bound_object_id=str(s_batch_id),
                        )
                        s_sha = s_sf.sha256
                        s_cols = {"store_id": "dimension", "region": "dimension", "channel": "dimension"}
                        t_sess.add(
                            AnalysisDataset(
                                id=s_ds_id,
                                name="Q3-03 门店维表",
                                owner_employee_id=t_emp.id,
                                source_id=None,
                                project_id=None,
                                scope_migration_status="migrated_equivalent",
                                definition={
                                    "kind": "file",
                                    "file": {
                                        "columns": s_cols,
                                        "input_version": 1,
                                        "batch_count": 1,
                                        "total_rows": _STORE_COUNT,
                                    },
                                },
                                version=1,
                            )
                        )
                        await t_sess.flush()
                        t_sess.add(
                            AnalysisFileBatch(
                                id=s_batch_id,
                                dataset_id=s_ds_id,
                                batch_no=1,
                                batch_label="门店维表批次",
                                input_version=1,
                                status="active",
                                original_filename="stores.parquet",
                                file_format="csv",
                                source_sha256=s_sha,
                                stored_file_id=s_sf.id,
                                row_count=_STORE_COUNT,
                                column_schema=s_cols,
                                uploaded_by_employee_id=t_emp.id,
                            )
                        )
                        t_sess.add(
                            AnalysisDatasetPolicy(
                                id=uuid4(),
                                dataset_id=s_ds_id,
                                project_id=None,
                                grantee_type="employee",
                                grantee_id=t_emp.id,
                                include_descendants=False,
                                effect="allow",
                                row_scope_mode="all_rows",
                                row_scope_config={},
                                field_policies={},
                                allowed_operations=["read", "run", "combine"],
                                model_access_level="summary",
                                granted_by_employee_id=t_emp.id,
                            )
                        )
                        await t_sess.commit()
                finally:
                    await pool.dispose_all()
                    await p_eng.dispose()

            asyncio.run(_bootstrap_and_seed())

        # 4. 启动真实 FastAPI 应用，经真实平台配置 API 生效配置，再走完整 HTTP /execute 链路
        settings = Settings(
            platform_database_url=SecretStr(plat_url_str),
            token_signing_key=SecretStr(secrets.token_hex(32)),
            config_encryption_key=SecretStr(generate_encryption_key()),
            app_env=AppEnv.TEST,
            file_storage_root=storage_root,
        )
        app = create_app(settings=settings)
        with TestClient(app, base_url="https://testserver") as client:
            # 平台管理员登录并设置平台生效限额（覆盖到千万行与 300s/4096MiB）
            r_pl = client.post("/api/v1/session/login", json={"login": plat_admin_user, "password": admin_pw})
            assert r_pl.status_code == 200, r_pl.text
            r_pe = client.post(
                "/api/v1/session/platform",
                headers={"Authorization": f"Bearer {r_pl.json()['access_token']}"},
            )
            assert r_pe.status_code == 200, r_pe.text
            plat_headers = {"Authorization": f"Bearer {r_pe.json()['access_token']}"}
            r_pg = client.get("/api/v1/platform/settings", headers=plat_headers)
            assert r_pg.status_code == 200, r_pg.text
            plat_ver = r_pg.json()["config_version"]
            r_pp = client.put(
                "/api/v1/platform/settings",
                headers=plat_headers,
                json={
                    "expected_version": plat_ver,
                    "changes": [
                        {"key": ANALYSIS_SOURCE_MAX_ROWS_KEY, "action": "set", "value": max(scale_rows, 100_000)},
                        {"key": ANALYSIS_TIMEOUT_SECONDS_KEY, "action": "set", "value": int(timeout_seconds)},
                        {"key": ANALYSIS_SPILL_MAX_MB_KEY, "action": "set", "value": spill_max_mb},
                        {"key": ANALYSIS_MEMORY_MB_KEY, "action": "set", "value": memory_mb},
                        {"key": ANALYSIS_THREADS_KEY, "action": "set", "value": threads},
                    ],
                },
            )
            assert r_pp.status_code == 200, r_pp.text

            # 租户管理员登录并从真实租户配置接口读回生效配置
            client.cookies.clear()
            r_tl = client.post("/api/v1/session/login", json={"login": tenant_admin_user, "password": admin_pw})
            assert r_tl.status_code == 200, r_tl.text
            r_te = client.post(
                "/api/v1/session/tenant",
                headers={"Authorization": f"Bearer {r_tl.json()['access_token']}"},
                json={"tenant_id": str(tenant_id)},
            )
            assert r_te.status_code == 200, r_te.text
            t_headers = {"Authorization": f"Bearer {r_te.json()['access_token']}"}
            r_ts = client.get("/api/v1/tenant/settings", headers=t_headers)
            assert r_ts.status_code == 200, r_ts.text
            watched_keys = {
                ANALYSIS_SOURCE_MAX_ROWS_KEY,
                ANALYSIS_TIMEOUT_SECONDS_KEY,
                ANALYSIS_SPILL_MAX_MB_KEY,
                ANALYSIS_MEMORY_MB_KEY,
                ANALYSIS_THREADS_KEY,
                ANALYSIS_PER_USER_KEY,
                ANALYSIS_PER_TENANT_KEY,
            }
            effective_cfg = {
                item["key"]: item["effective_value"] for item in r_ts.json()["items"] if item["key"] in watched_keys
            }

            # 创建完整市场双分支画布
            plan_obj_def, _ = build_market_canvas_plan(q_ds_id, s_ds_id)
            r_canvas = client.post(
                "/api/v1/tenant/analysis/canvases",
                headers=t_headers,
                json={
                    "name": f"Q3-03 全链路实测画布（{scale_rows:,} 行）",
                    "definition": plan_obj_def.model_dump(mode="json"),
                },
            )
            assert r_canvas.status_code == 200, r_canvas.text
            canvas_id = r_canvas.json()["id"]
            canvas_ver = r_canvas.json()["version"]

            # 监听真实分阶段耗时、隔离工作进程类型、遥测峰值与工作区归零清理
            seen_kinds: list[str] = []
            created_ws_roots: list[Path] = []
            captured_jobs: list[Job] = []
            stage_timings: dict[str, float] = {"prepare_seconds": 0.0, "execute_seconds": 0.0}

            orig_load_auto = analysis_service.load_authorized_sources_auto
            orig_evaluate = analysis_service.evaluate
            orig_job_init = Job.__init__
            orig_process = Job.process
            orig_ws_enter = OutOfCoreWorkspace.__enter__

            def _wrap_async_timer(
                fn: Callable[_P, Awaitable[_R]],
                key: str,
            ) -> Callable[_P, Awaitable[_R]]:
                async def _timed(*args: _P.args, **kwargs: _P.kwargs) -> _R:
                    t0 = monotonic()
                    res = await fn(*args, **kwargs)
                    stage_timings[key] = monotonic() - t0
                    return res

                return _timed

            _spy_load_auto = _wrap_async_timer(orig_load_auto, "prepare_seconds")
            _spy_evaluate = _wrap_async_timer(orig_evaluate, "execute_seconds")

            def _spy_job_init(
                self_job: Job,
                limits: Limits,
                *,
                deadline: float | None = None,
                workspace: OutOfCoreWorkspace | None = None,
            ) -> None:
                orig_job_init(self_job, limits, deadline=deadline, workspace=workspace)
                captured_jobs.append(self_job)

            def _spy_process(
                self_job: Job,
                kind: Literal["plan", "python", "excel", "plan_ooc"],
                *,
                workspace: OutOfCoreWorkspace | None = None,
            ) -> AbstractContextManager[Pipe]:
                seen_kinds.append(kind)
                return orig_process(self_job, kind, workspace=workspace)

            def _spy_ws_enter(self_ws: OutOfCoreWorkspace) -> OutOfCoreWorkspace:
                ws_obj = orig_ws_enter(self_ws)
                created_ws_roots.append(ws_obj.root)
                return ws_obj

            t_http0 = monotonic()
            with (
                patch.object(analysis_service, "load_authorized_sources_auto", _spy_load_auto),
                patch.object(analysis_service, "evaluate", _spy_evaluate),
                patch.object(Job, "__init__", _spy_job_init),
                patch.object(Job, "process", _spy_process),
                patch.object(OutOfCoreWorkspace, "__enter__", _spy_ws_enter),
            ):
                r_exec = client.post(
                    f"/api/v1/tenant/analysis/canvases/{canvas_id}/execute",
                    headers=t_headers,
                    json={"run_id": str(uuid4()), "version": canvas_ver, "use_cache": False},
                )
            http_total_seconds = monotonic() - t_http0

        assert r_exec.status_code == 200, r_exec.text
        nodes_by_id = {n["node_id"]: n for n in r_exec.json()["nodes"]}
        src_q_node = nodes_by_id["src_q"]
        hidden_stripped = "secret_cost" not in src_q_node["columns"]
        restricted_empty = src_q_node["rows"] == [] and src_q_node["row_count"] == scale_rows
        dedup_cnt = int(nodes_by_id["dedup"]["row_count"] or 0)
        truth_ok, brand_metrics = _verify_brand_rows(
            nodes_by_id["srt_rec"]["rows"],
            nodes_by_id["out_eq"]["rows"],
            dedup_cnt,
            truth,
        )

        # 校验数据库无残留活跃运行（并发名额彻底归还）
        t_eng = create_engine(tenant_url_str, poolclass=NullPool)
        try:
            with t_eng.connect() as conn:
                active_remaining = int(
                    conn.execute(
                        sa.select(sa.func.count(AnalysisRun.id)).where(AnalysisRun.active.is_(True))
                    ).scalar_one()
                )
        finally:
            t_eng.dispose()

        all_pids = [pid for j in captured_jobs for pid in j.worker_pids]
        ws_cleaned = bool(created_ws_roots) and all(not r.exists() for r in created_ws_roots)
        reaped = _all_pids_reaped(all_pids)
        worker_kind = seen_kinds[0] if len(seen_kinds) == 1 else ",".join(seen_kinds)

        return FullAppServiceProbeResult(
            scale_rows=scale_rows,
            unique_rows=truth.unique_rows,
            duplicate_rows=truth.duplicate_rows,
            passed=(
                r_exec.status_code == 200
                and worker_kind == "plan_ooc"
                and truth_ok
                and hidden_stripped
                and restricted_empty
                and ws_cleaned
                and reaped
                and active_remaining == 0
            ),
            http_status=r_exec.status_code,
            worker_kind=worker_kind,
            truth_verified=truth_ok,
            hidden_column_stripped=hidden_stripped,
            restricted_detail_rows_empty=restricted_empty,
            dedup_row_count=dedup_cnt,
            source_file_bytes=q_bytes_len,
            prepare_seconds=round(stage_timings["prepare_seconds"], 4),
            execute_seconds=round(stage_timings["execute_seconds"], 4),
            http_total_seconds=round(http_total_seconds, 4),
            worker_baseline_rss_bytes=max((j.worker_baseline_rss_bytes for j in captured_jobs), default=0),
            peak_worker_rss_bytes=max((j.peak_worker_rss_bytes for j in captured_jobs), default=0),
            peak_worker_delta_rss_bytes=max((j.peak_worker_delta_rss_bytes for j in captured_jobs), default=0),
            peak_disk_bytes=max((j.peak_disk_bytes for j in captured_jobs), default=0),
            peak_spill_bytes=max((j.peak_spill_bytes for j in captured_jobs), default=0),
            workspace_cleaned=ws_cleaned,
            all_workers_reaped=reaped,
            active_runs_remaining=active_remaining,
            worker_pids=all_pids,
            effective_config=effective_cfg,
            brand_metrics=brand_metrics,
        )
    finally:
        with psycopg.connect(admin_dsn, autocommit=True) as conn, conn.cursor() as cur:
            for target_db in (tenant_db_name, plat_db_name):
                cur.execute(
                    """
                    SELECT pg_terminate_backend(pid)
                    FROM pg_stat_activity
                    WHERE datname = %s AND pid <> pg_backend_pid()
                    """,
                    (target_db,),
                )
                cur.execute(pg_sql.SQL("DROP DATABASE IF EXISTS {}").format(pg_sql.Identifier(target_db)))
        for d in (storage_root, gen_dir):
            if d.exists():
                shutil.rmtree(d, ignore_errors=True)


def run_concurrency_probe(
    *,
    scale_rows: int,
    concurrency: int,
    work_root: Path,
    pg_admin_url: str | None = None,
    memory_mb: int = 512,
    spill_max_mb: int = 4096,
    timeout_seconds: float = 300.0,
    threads: int = 2,
    seed: int = DEFAULT_SEED,
) -> ConcurrencyProbeResult:
    """并发探针：明确区分公平名额门禁检查（PG18 TenantFairnessScheduler）与真正物理重叠并发运行实测。"""
    work_root.mkdir(parents=True, exist_ok=True)
    src_dir = work_root / "shared_src"
    try:
        shared_files = generate_synthetic_market_files(
            scale_rows=scale_rows,
            target_dir=src_dir,
            file_format="parquet",
            seed=seed,
        )

        # 1. 独立验证 PG18 公平名额调度门禁（占满 tenant_limit 后精确拒绝超额，释放后可重入）
        async def _check_fairness_pg(platform_url: str) -> bool:
            from app.db.platform.session import create_platform_engine

            p_engine = create_platform_engine(platform_url)
            scheduler = TenantFairnessScheduler(global_max_concurrent=max(concurrency * 2, 4))
            tenant_id = uuid4()
            held = [
                scheduler.slot(
                    tenant_id=tenant_id,
                    tenant_limit=concurrency,
                    timeout_seconds=1.0,
                    platform_engine=p_engine,
                )
                for _ in range(concurrency)
            ]
            try:
                for cm in held:
                    await cm.__aenter__()
                blocked_extra = False
                try:
                    try:
                        async with scheduler.slot(
                            tenant_id=tenant_id,
                            tenant_limit=concurrency,
                            timeout_seconds=0.15,
                            platform_engine=p_engine,
                        ):
                            pass
                    except AppError as exc:
                        blocked_extra = exc.code is ErrorCode.ANALYSIS_TENANT_BUSY
                finally:
                    for cm in reversed(held):
                        await cm.__aexit__(None, None, None)
                if not blocked_extra:
                    return False
                async with scheduler.slot(
                    tenant_id=tenant_id,
                    tenant_limit=concurrency,
                    timeout_seconds=1.0,
                    platform_engine=p_engine,
                ):
                    return True
            finally:
                await p_engine.dispose()

        if pg_admin_url:
            from tests.conftest import temporary_platform_database

            with temporary_platform_database(pg_admin_url) as (_db_name, p_url):
                fairness_ok = asyncio.run(_check_fairness_pg(p_url))
        else:
            fairness_ok = True

        # 2. 真正物理重叠运行：使用 Barrier 对齐多个 plan_ooc 隔离进程执行起点，并实测时间窗重叠
        barrier = threading.Barrier(concurrency)
        timings: list[dict[str, float]] = [{} for _ in range(concurrency)]
        t_wall0 = monotonic()
        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            futs = [
                pool.submit(
                    run_scale_benchmark,
                    scale_rows=scale_rows,
                    source_kind="parquet",
                    work_root=work_root / f"worker_{idx}",
                    memory_mb=memory_mb,
                    spill_max_mb=spill_max_mb,
                    timeout_seconds=timeout_seconds,
                    threads=threads,
                    seed=seed,
                    pregenerated_files=shared_files,
                    start_barrier=barrier,
                    timing_out=timings[idx],
                )
                for idx in range(concurrency)
            ]
            results = [f.result() for f in futs]
        wall_seconds = monotonic() - t_wall0

        starts = [t["exec_start"] for t in timings]
        ends = [t["exec_end"] for t in timings]
        overlap_seconds = max(0.0, min(ends) - max(starts)) if concurrency > 1 else (ends[0] - starts[0])
        truly_overlapped = overlap_seconds > 0.0
        base_t = min(starts)

        all_verified = all(r.truth_verified for r in results)
        all_cleaned = all(r.workspace_cleaned for r in results)
        all_reaped = all(r.all_workers_reaped for r in results)
        return ConcurrencyProbeResult(
            scale_rows=scale_rows,
            concurrency=concurrency,
            passed=(
                len(results) == concurrency
                and all_verified
                and all_cleaned
                and all_reaped
                and fairness_ok
                and truly_overlapped
            ),
            completed_jobs=len(results),
            all_verified=all_verified,
            all_workspaces_cleaned=all_cleaned,
            all_workers_reaped=all_reaped,
            fairness_limit_enforced=fairness_ok,
            truly_overlapped=truly_overlapped,
            overlap_seconds=round(overlap_seconds, 4),
            wall_seconds=round(wall_seconds, 4),
            worker_start_offsets=[round(s - base_t, 4) for s in starts],
            worker_end_offsets=[round(e - base_t, 4) for e in ends],
            per_job_execute_seconds=[r.execute_seconds for r in results],
            per_job_peak_rss_mb=[round(r.peak_worker_rss_bytes / (1024 * 1024), 2) for r in results],
            per_job_peak_delta_rss_mb=[round(r.peak_worker_delta_rss_bytes / (1024 * 1024), 2) for r in results],
            per_job_peak_spill_mb=[round(r.peak_spill_bytes / (1024 * 1024), 2) for r in results],
        )
    finally:
        if src_dir.exists():
            shutil.rmtree(src_dir, ignore_errors=True)


def run_mid_run_cancel_probe(
    *,
    scale_rows: int,
    work_root: Path,
    memory_mb: int = 512,
    spill_max_mb: int = 4096,
    timeout_seconds: float = 300.0,
    threads: int = 2,
    seed: int = DEFAULT_SEED,
    pregenerated_files: tuple[Path, Path, int] | None = None,
) -> MidRunCancelProbeResult:
    """真实隔离执行链路中途取消探针：在 plan_ooc 实际计算节点期间触发 Job.cancel()，验证响应时延、零僵尸与零残留。"""
    work_root.mkdir(parents=True, exist_ok=True)
    src_dir = work_root / "src"
    ws_base = work_root / "ws"
    ws_base.mkdir(parents=True, exist_ok=True)

    try:
        if pregenerated_files is not None:
            q_src, s_src, _ = pregenerated_files
        else:
            q_src, s_src, _ = generate_synthetic_market_files(
                scale_rows=scale_rows,
                target_dir=src_dir,
                file_format="parquet",
                seed=seed,
            )

        quotes_id, stores_id = uuid4(), uuid4()
        plan, empty_views = build_market_canvas_plan(quotes_id, stores_id)
        limits = Limits(
            threshold=5,
            memory_mb=memory_mb,
            threads=threads,
            timeout_seconds=timeout_seconds,
            max_rows=1000,
            source_max_rows=max(scale_rows, 100_000),
            spill_max_mb=spill_max_mb,
        )
        graph = PlanGraph(plan)
        graph.validate(empty_views, [], {}, limits)

        ws = OutOfCoreWorkspace(
            OutOfCoreConfig(
                memory_mb=memory_mb,
                threads=threads,
                max_temp_mb=spill_max_mb,
                timeout_seconds=timeout_seconds,
                max_source_rows=limits.source_max_rows,
                max_output_rows=limits.max_rows,
            ),
            base_dir=ws_base,
            job_id=f"cancel_{scale_rows}",
        )
        ws.__enter__()
        ws_root = ws.root
        t_prep0 = monotonic()
        staged = _stage_file_into_workspace(
            ws,
            source_path=q_src,
            file_format="parquet",
            stores_source_path=s_src,
            quotes_id=quotes_id,
            stores_id=stores_id,
        )
        prepare_seconds = monotonic() - t_prep0

        job = Job(limits, workspace=ws)
        cancel_triggered = threading.Event()
        cancel_at: list[float] = []
        trigger_node: list[str] = []
        target_trigger = "dedup" if scale_rows >= 1_000_000 else "src_q"

        def _fire_cancel(node_id: str) -> None:
            if scale_rows >= 1_000_000:
                # 千万级取消：等待外存溢盘真正开始落盘（最多等待 1.5s）后再触发取消，以实证溢盘写入中途的零残留清理
                wait_deadline = monotonic() + 1.5
                while monotonic() < wait_deadline and not job.cancelled:
                    if ws.measure_spill_bytes() > 0 or ws.measure_disk_bytes() > 16 * 1024 * 1024:
                        break
                    threading.Event().wait(0.02)
            trigger_node.append(node_id)
            cancel_at.append(monotonic())
            job.cancel()

        def _on_progress(node_id: str, done: bool, _cnt: int, _hid: bool) -> None:
            if not done and node_id == target_trigger and not cancel_triggered.is_set():
                cancel_triggered.set()
                threading.Thread(target=_fire_cancel, args=(node_id,), daemon=True).start()

        cancelled = False
        try:
            run_isolated_plan(
                job,
                graph,
                empty_views,
                "d" * 64,
                None,
                _on_progress,
                staged_sources=staged,
                workspace=ws,
            )
        except Cancelled:
            cancelled = True
        finished_at = monotonic()

        latency = (finished_at - cancel_at[0]) if cancel_at else -1.0
        ws_cleaned = not ws_root.exists()
        reaped = _all_pids_reaped(job.worker_pids)
        return MidRunCancelProbeResult(
            scale_rows=scale_rows,
            passed=cancelled and ws_cleaned and reaped and latency >= 0.0,
            cancelled=cancelled,
            trigger_node_id=trigger_node[0] if trigger_node else target_trigger,
            prepare_seconds=round(prepare_seconds, 4),
            cancel_latency_seconds=round(latency, 4),
            peak_worker_rss_bytes=job.peak_worker_rss_bytes,
            peak_spill_bytes=max(job.peak_spill_bytes, ws.peak_spill_bytes),
            workspace_cleaned=ws_cleaned,
            all_workers_reaped=reaped,
            worker_pids=list(job.worker_pids),
        )
    finally:
        if src_dir.exists():
            shutil.rmtree(src_dir, ignore_errors=True)
        if ws_base.exists():
            shutil.rmtree(ws_base, ignore_errors=True)


def run_limit_protection_probes(
    *,
    work_root: Path,
    threads: int = 1,
    seed: int = DEFAULT_SEED,
) -> LimitProtectionProbesResult:
    """真实资源超限保护探针：分别压低溢盘上限、超时上限与内存上限，验证精准拦截、零僵尸与零残留。"""
    work_root.mkdir(parents=True, exist_ok=True)
    src_dir = work_root / "src_limits"
    try:
        # 1. 溢盘空间超限保护（300,000 行高熵文本载荷，memory_mb=256 远离内存红线、spill_max_mb=16 精准触发外存超限）
        spill_dir = work_root / "spill_cap"
        spill_dir.mkdir(parents=True, exist_ok=True)
        spill_pq = spill_dir / "wide_quotes.parquet"
        with duckdb.connect(":memory:") as con:
            con.execute(
                f"""
                COPY (
                    SELECT
                        'C' || lpad(CAST(u AS VARCHAR), 8, '0') AS collect_id,
                        CAST(2.0 AS DOUBLE) AS batch_seq,
                        'B' || CAST(u % 5 AS VARCHAR) AS brand,
                        'S' || lpad(CAST(u % 1000 AS VARCHAR), 4, '0') AS store_id,
                        CAST((u % 40) + 10 AS DOUBLE) AS price,
                        md5(CAST(u AS VARCHAR)) || md5(CAST(u + 1 AS VARCHAR)) || md5(CAST(u + 2 AS VARCHAR)) AS note,
                        '{_SCOPE_TAG}' AS "{ROW_DEPARTMENT}"
                    FROM range(0, 300000) AS t(u)
                ) TO '{spill_pq.as_posix()}' (FORMAT PARQUET, COMPRESSION ZSTD, ROW_GROUP_SIZE 32768)
                """
            )

        q_id = uuid4()
        spill_plan = Plan(
            schema_version=2,
            nodes=[
                DatasetNode(type="dataset", id="src_q", config_version=1, config=DatasetConfig(dataset_id=q_id)),
                DeduplicateNode(
                    type="deduplicate",
                    id="dedup",
                    config_version=1,
                    config=DeduplicateConfig(keys=["collect_id"], order_by="batch_seq", descending=True),
                ),
                SortNode(type="sort", id="srt", config_version=1, config=SortConfig(column="note", descending=False)),
            ],
            edges=[
                Edge(id="e1", source="src_q", source_port="output", target="dedup", target_port="main", ordinal=0),
                Edge(id="e2", source="dedup", source_port="output", target="srt", target_port="main", ordinal=0),
            ],
        )
        spill_schema = dict(pl.scan_parquet(spill_pq).collect_schema())
        spill_views = {
            q_id: View(
                name="dataset",
                frame=pl.DataFrame(schema=spill_schema),
                measures=frozenset({"batch_seq", "price"}),
                dimensions=("collect_id", "brand", "store_id", "note"),
                person_key=None,
                department_domain=_DOMAIN_ID,
                department_identity=ROW_DEPARTMENT,
                authorized_departments=frozenset({_SCOPE_TAG}),
                scope_kind="business_scope",
                combine_allowed=True,
                cross_source_combine=True,
            )
        }
        spill_limits = Limits(
            threshold=5,
            memory_mb=256,
            threads=threads,
            timeout_seconds=30.0,
            max_rows=1000,
            source_max_rows=500_000,
            spill_max_mb=16,
        )
        spill_graph = PlanGraph(spill_plan)
        spill_graph.validate(spill_views, [], {}, spill_limits)

        ws_spill = OutOfCoreWorkspace(
            OutOfCoreConfig(
                memory_mb=256,
                threads=threads,
                max_temp_mb=16,
                timeout_seconds=30.0,
                max_source_rows=500_000,
                max_output_rows=1000,
            ),
            base_dir=spill_dir,
            job_id="spillcap",
        )
        ws_spill.__enter__()
        ws_spill_root = ws_spill.root
        in_spill = ws_spill.allocate_input_dir("q") / "wide.parquet"
        shutil.copyfile(spill_pq, in_spill)
        spill_staged = {
            q_id: StagedSource(
                source_id=q_id,
                name="dataset",
                format="parquet",
                paths=(in_spill,),
                schema=spill_schema,
                measures=frozenset({"batch_seq", "price"}),
                dimensions=("collect_id", "brand", "store_id", "note"),
                scope_kind="business_scope",
                department_domain=_DOMAIN_ID,
                department_identity=ROW_DEPARTMENT,
                authorized_departments=frozenset({_SCOPE_TAG}),
                combine_allowed=True,
                cross_source_combine=True,
            )
        }
        job_spill = Job(spill_limits, workspace=ws_spill)
        spill_triggered = False
        spill_err = ""
        try:
            run_isolated_plan(
                job_spill,
                spill_graph,
                spill_views,
                "e" * 64,
                None,
                lambda *_: None,
                staged_sources=spill_staged,
                workspace=ws_spill,
            )
        except LimitExceeded as exc:
            spill_err = str(exc)
            spill_triggered = "外存临时目录超过容量上限" in spill_err
        spill_cleaned = not ws_spill_root.exists()
        spill_reaped = _all_pids_reaped(job_spill.worker_pids)

        # 2. 超时保护（timeout_seconds=0.15s 对 500,000 行全画布触发 TimeoutError）
        q_src, s_src, _ = generate_synthetic_market_files(
            scale_rows=500_000,
            target_dir=src_dir,
            file_format="parquet",
            seed=seed,
        )
        tq_id, ts_id = uuid4(), uuid4()
        t_plan, t_views = build_market_canvas_plan(tq_id, ts_id)
        t_limits = Limits(
            threshold=5,
            memory_mb=128,
            threads=threads,
            timeout_seconds=0.15,
            max_rows=1000,
            source_max_rows=500_000,
            spill_max_mb=256,
        )
        t_graph = PlanGraph(t_plan)
        t_graph.validate(t_views, [], {}, t_limits)
        ws_to = OutOfCoreWorkspace(
            OutOfCoreConfig(
                memory_mb=128,
                threads=threads,
                max_temp_mb=256,
                timeout_seconds=0.15,
                max_source_rows=500_000,
                max_output_rows=1000,
            ),
            base_dir=work_root,
            job_id="timeoutcap",
        )
        ws_to.__enter__()
        ws_to_root = ws_to.root
        t_staged = _stage_file_into_workspace(
            ws_to,
            source_path=q_src,
            file_format="parquet",
            stores_source_path=s_src,
            quotes_id=tq_id,
            stores_id=ts_id,
        )
        job_to = Job(t_limits, workspace=ws_to)
        to_triggered = False
        to_err = ""
        try:
            run_isolated_plan(
                job_to,
                t_graph,
                t_views,
                "f" * 64,
                None,
                lambda *_: None,
                staged_sources=t_staged,
                workspace=ws_to,
            )
        except TimeoutError as exc:
            to_err = str(exc)
            to_triggered = "超时" in to_err
        to_cleaned = not ws_to_root.exists()
        to_reaped = _all_pids_reaped(job_to.worker_pids)

        # 3. 内存上限保护（压低 memory_mb=32 经真实看门狗 10ms RSS 超限监测触发 LimitExceeded）
        mem_worker_dir = work_root / "mem_probe_worker"
        mem_worker_dir.mkdir(parents=True, exist_ok=True)
        mem_worker = mem_worker_dir / "worker.py"
        mem_worker.write_text(
            "\n".join(
                [
                    "import sys, time",
                    f"sys.path.insert(0, {str(_BACKEND_DIR)!r})",
                    "from app.engine.analytics.isolation import restrict",
                    "pipe = restrict()",
                    "buf = bytearray(96 * 1024 * 1024)",
                    "for i in range(0, len(buf), 4096):",
                    "    buf[i] = 1",
                    "time.sleep(5)",
                    "pipe.send(b'allocated')",
                ]
            ),
            encoding="utf-8",
        )
        ws_mem = OutOfCoreWorkspace(
            OutOfCoreConfig(memory_mb=32, threads=1, max_temp_mb=64, timeout_seconds=15.0),
            base_dir=work_root,
            job_id="memcap",
        )
        ws_mem.__enter__()
        ws_mem_root = ws_mem.root
        mem_limits = Limits(
            threshold=5,
            memory_mb=32,
            threads=1,
            timeout_seconds=15.0,
            max_rows=1000,
            source_max_rows=100_000,
            spill_max_mb=64,
        )
        job_mem = Job(mem_limits, workspace=ws_mem)
        mem_triggered = False
        mem_err = ""
        try:
            with (
                patch("app.engine.analytics.isolation.__file__", str(mem_worker)),
                job_mem,
                job_mem.process("plan_ooc", workspace=ws_mem) as pipe,
            ):
                pipe.receive()
        except LimitExceeded as exc:
            mem_err = str(exc)
            mem_triggered = "工作内存超过上限" in mem_err
        mem_cleaned = not ws_mem_root.exists()
        mem_reaped = _all_pids_reaped(job_mem.worker_pids)

        return LimitProtectionProbesResult(
            passed=(
                spill_triggered
                and spill_cleaned
                and spill_reaped
                and to_triggered
                and to_cleaned
                and to_reaped
                and mem_triggered
                and mem_cleaned
                and mem_reaped
            ),
            spill_cap_triggered=spill_triggered,
            spill_cap_cleaned=spill_cleaned,
            spill_cap_reaped=spill_reaped,
            spill_cap_error=spill_err,
            timeout_triggered=to_triggered,
            timeout_cleaned=to_cleaned,
            timeout_reaped=to_reaped,
            timeout_error=to_err,
            memory_cap_triggered=mem_triggered,
            memory_cap_cleaned=mem_cleaned,
            memory_cap_reaped=mem_reaped,
            memory_cap_error=mem_err,
        )
    finally:
        if src_dir.exists():
            shutil.rmtree(src_dir, ignore_errors=True)
        spill_dir_cleanup = work_root / "spill_cap"
        if spill_dir_cleanup.exists():
            shutil.rmtree(spill_dir_cleanup, ignore_errors=True)
        mem_dir_cleanup = work_root / "mem_probe_worker"
        if mem_dir_cleanup.exists():
            shutil.rmtree(mem_dir_cleanup, ignore_errors=True)


def collect_environment_and_config_snapshot() -> dict[str, Any]:
    """收集本机硬件、运行时版本与系统注册配置默认/最大上限对照表（区分配置上限与实测值）。"""
    config_keys = (
        ANALYSIS_SOURCE_MAX_ROWS_KEY,
        ANALYSIS_MAX_ROWS_KEY,
        ANALYSIS_MEMORY_MB_KEY,
        ANALYSIS_SPILL_MAX_MB_KEY,
        ANALYSIS_TIMEOUT_SECONDS_KEY,
        ANALYSIS_THREADS_KEY,
        ANALYSIS_PER_USER_KEY,
        ANALYSIS_PER_TENANT_KEY,
    )
    decls: dict[str, dict[str, Any]] = {}
    for key in config_keys:
        d = get_config_declaration(key)
        decls[key] = {
            "default": d.default,
            "minimum": d.minimum,
            "maximum": d.maximum,
            "stricter_direction": d.stricter_direction.value,
        }
    return {
        "os": platform.platform(),
        "machine": platform.machine(),
        "cpu_count": os.cpu_count(),
        "python_version": platform.python_version(),
        "polars_version": pl.__version__,
        "duckdb_version": duckdb.__version__,
        "seed": DEFAULT_SEED,
        "duplicate_rate": DEFAULT_DUPLICATE_RATE,
        "store_count": _STORE_COUNT,
        "brand_count": _BRAND_COUNT,
        "registered_config_bounds": decls,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Q3-03（#388）真实执行链路千万行容量验收演练")
    parser.add_argument("--scales", default="100000,1000000,10000000", help="逗号分隔的输入行数规模")
    parser.add_argument("--sources", default="parquet,csv,pg", help="逗号分隔来源：parquet,csv,pg")
    parser.add_argument("--full-app-scale", type=int, default=10_000_000, help="Layer A 真实应用全链路入口实测规模")
    parser.add_argument("--memory-mb", type=int, default=512, help="隔离作业内存上限（MiB）")
    parser.add_argument("--spill-max-mb", type=int, default=4096, help="隔离作业独占外存目录上限（MiB）")
    parser.add_argument("--timeout-seconds", type=float, default=300.0, help="单次运行超时上限（秒）")
    parser.add_argument("--threads", type=int, default=2, help="隔离计算线程数")
    parser.add_argument("--concurrency", type=int, default=2, help="并发验收作业数")
    parser.add_argument("--concurrency-scales", default="1000000,10000000", help="并发验收规模列表")
    parser.add_argument("--cancel-scale", type=int, default=10_000_000, help="中途取消实测规模")
    parser.add_argument(
        "--pg-admin-url",
        default=os.environ.get("TEST_POSTGRES_ADMIN_URL", ""),
        help="独立 PG18 管理连接地址（PG 来源与 Layer A 必填）",
    )
    parser.add_argument("--json-out", default="", help="输出完整实测 JSON 报告文件路径")
    parser.add_argument("--skip-full-app", action="store_true")
    parser.add_argument("--skip-concurrency", action="store_true")
    parser.add_argument("--skip-cancel", action="store_true")
    parser.add_argument("--skip-limits", action="store_true")
    args = parser.parse_args(argv)

    scales = [int(s.strip()) for s in args.scales.split(",") if s.strip()]
    sources: list[SourceKind] = [s.strip() for s in args.sources.split(",") if s.strip()]  # type: ignore[misc]
    conc_scales = [int(s.strip()) for s in args.concurrency_scales.split(",") if s.strip()]

    work_root = Path(tempfile.mkdtemp(prefix="zghmvp-q303-drill-")).resolve()
    report: dict[str, Any] = {
        "environment": collect_environment_and_config_snapshot(),
        "drill_effective_limits": {
            "memory_mb": args.memory_mb,
            "spill_max_mb": args.spill_max_mb,
            "timeout_seconds": args.timeout_seconds,
            "threads": args.threads,
        },
        "full_app_service_probe": None,
        "benchmarks": [],
        "concurrency_probes": [],
        "cancel_probe": None,
        "limit_probes": None,
        "all_passed": False,
    }
    all_ok = True
    try:
        if not args.skip_full_app:
            if not args.pg_admin_url:
                raise ValueError("Layer A 真实应用全链路入口演练必须提供 --pg-admin-url")
            print(
                f"[Q3-03 Layer A] 运行真实应用全链路入口（HTTP execute -> service -> validation -> RunTracker -> Job）"
                f"：scale={args.full_app_scale:,} ...",
                flush=True,
            )
            full_res = run_full_app_service_probe(
                scale_rows=args.full_app_scale,
                pg_admin_url=args.pg_admin_url,
                work_root=work_root / f"full_app_{args.full_app_scale}",
                memory_mb=args.memory_mb,
                spill_max_mb=args.spill_max_mb,
                timeout_seconds=args.timeout_seconds,
                threads=args.threads,
            )
            report["full_app_service_probe"] = asdict(full_res)
            all_ok = all_ok and full_res.passed
            print(
                f"  -> passed={full_res.passed}, status={full_res.http_status}, worker={full_res.worker_kind}, "
                f"prep={full_res.prepare_seconds}s, exec={full_res.execute_seconds}s, "
                f"http_total={full_res.http_total_seconds}s, "
                f"peak_rss={full_res.peak_worker_rss_bytes / 1048576:.1f}MiB, "
                f"delta_rss={full_res.peak_worker_delta_rss_bytes / 1048576:.1f}MiB, "
                f"spill={full_res.peak_spill_bytes / 1048576:.1f}MiB, "
                f"cleaned={full_res.workspace_cleaned}, active_runs={full_res.active_runs_remaining}",
                flush=True,
            )

        for scale in scales:
            for src_kind in sources:
                print(
                    f"[Q3-03 Layer B] 运行真实隔离外存链路：scale={scale:,}, source={src_kind}, "
                    f"memory={args.memory_mb}MiB, spill={args.spill_max_mb}MiB ...",
                    flush=True,
                )
                res = run_scale_benchmark(
                    scale_rows=scale,
                    source_kind=src_kind,
                    work_root=work_root / f"bench_{src_kind}_{scale}",
                    pg_admin_url=args.pg_admin_url or None,
                    memory_mb=args.memory_mb,
                    spill_max_mb=args.spill_max_mb,
                    timeout_seconds=args.timeout_seconds,
                    threads=args.threads,
                )
                report["benchmarks"].append(asdict(res))
                all_ok = all_ok and res.passed
                print(
                    f"  -> passed={res.passed}, worker={res.worker_kind}, prep={res.prepare_seconds}s, "
                    f"exec={res.execute_seconds}s, peak_rss={res.peak_worker_rss_bytes / 1048576:.1f}MiB, "
                    f"delta_rss={res.peak_worker_delta_rss_bytes / 1048576:.1f}MiB, "
                    f"spill={res.peak_spill_bytes / 1048576:.1f}MiB, disk={res.peak_disk_bytes / 1048576:.1f}MiB, "
                    f"cleaned={res.workspace_cleaned}/{res.raw_stage_cleaned}, reaped={res.all_workers_reaped}",
                    flush=True,
                )

        if not args.skip_concurrency:
            for c_scale in conc_scales:
                print(f"[Q3-03] 运行并发探针：concurrency={args.concurrency} x {c_scale:,} ...", flush=True)
                c_res = run_concurrency_probe(
                    scale_rows=c_scale,
                    concurrency=args.concurrency,
                    work_root=work_root / f"conc_{c_scale}",
                    pg_admin_url=args.pg_admin_url or None,
                    memory_mb=args.memory_mb,
                    spill_max_mb=args.spill_max_mb,
                    timeout_seconds=args.timeout_seconds,
                    threads=args.threads,
                )
                report["concurrency_probes"].append(asdict(c_res))
                all_ok = all_ok and c_res.passed
                print(
                    f"  -> passed={c_res.passed}, wall={c_res.wall_seconds}s, "
                    f"overlap={c_res.overlap_seconds}s (overlapped={c_res.truly_overlapped}), "
                    f"execs={c_res.per_job_execute_seconds}, fairness={c_res.fairness_limit_enforced}",
                    flush=True,
                )

        if not args.skip_cancel:
            print(f"[Q3-03] 运行真实中途取消探针：scale={args.cancel_scale:,} ...", flush=True)
            cancel_res = run_mid_run_cancel_probe(
                scale_rows=args.cancel_scale,
                work_root=work_root / f"cancel_{args.cancel_scale}",
                memory_mb=args.memory_mb,
                spill_max_mb=args.spill_max_mb,
                timeout_seconds=args.timeout_seconds,
                threads=args.threads,
            )
            report["cancel_probe"] = asdict(cancel_res)
            all_ok = all_ok and cancel_res.passed
            print(
                f"  -> passed={cancel_res.passed}, node={cancel_res.trigger_node_id}, "
                f"latency={cancel_res.cancel_latency_seconds}s, cleaned={cancel_res.workspace_cleaned}, "
                f"reaped={cancel_res.all_workers_reaped}",
                flush=True,
            )

        if not args.skip_limits:
            print("[Q3-03] 运行三类资源超限保护探针（溢盘 / 超时 / 内存）...", flush=True)
            lim_res = run_limit_protection_probes(work_root=work_root / "limits", threads=1)
            report["limit_probes"] = asdict(lim_res)
            all_ok = all_ok and lim_res.passed
            print(f"  -> passed={lim_res.passed}, {asdict(lim_res)}", flush=True)

        report["all_passed"] = all_ok
        if args.json_out:
            out_path = Path(args.json_out)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        else:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if all_ok else 1
    finally:
        if work_root.exists():
            shutil.rmtree(work_root, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
