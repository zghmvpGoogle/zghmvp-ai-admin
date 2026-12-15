"""第一阶段 P1-10（#317）千万行代表性市场分析容量验收与旧外表迁移/单租户恢复复演工具。

用法示例（在 backend/ 目录下）：
  # 快速冒烟（10 万行 + 迁移防放宽 + 单租户恢复复演）
  PYTHONPATH=. uv run --no-sync python scripts/p1_10_acceptance_drill.py --scales 100000

  # 正式三档容量压测（10 万 / 100 万 / 1000 万行，建议独占机器执行）
  PYTHONPATH=. uv run --no-sync python scripts/p1_10_acceptance_drill.py --scales 100000,1000000,10000000

安全红线：
1. 绝不在标准输出、日志或报告文件中打印任何数据库连接串、口令或密钥；
2. 所有合成基准库与演练租户库均在临时命名空间下创建，退出时在 finally 中彻底清理。
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import multiprocessing
import os
import secrets
import shutil
import sys
import tempfile
import threading
import time
from collections.abc import Generator
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4

import duckdb
import polars as pl
import psycopg
import sqlalchemy as sa
from alembic import command
from pydantic import SecretStr
from sqlalchemy import create_engine, select
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.ai.analysis import Facts
from app.auth.analysis_access import evaluate_dataset_access
from app.auth.authorization import TenantContext, load_tenant_grants
from app.auth.permissions import (
    ANALYSIS_DATASET_READ,
    ORG_DEPARTMENT_READ,
    PermissionScope,
    list_permission_codes,
)
from app.core.config_store import ConfigStore, bind_config_store
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import SecretBox, build_secret_aad, generate_encryption_key
from app.core.settings import AppEnv, Settings
from app.db.platform.accounts import PlatformAccount, PlatformAccountStatus
from app.db.platform.plans import Plan, PlanStatus
from app.db.platform.tenants import Tenant, TenantLifecycleStatus, TenantMigrationStatus
from app.db.tenant.analysis import (
    AnalysisDataset,
    AnalysisDatasetPolicy,
    DatasetRowScopeMode,
    DatasetScopeMigrationStatus,
)
from app.db.tenant.data_sources import DataSourceDbKind, DataSourceSslMode, DataSourceStatus, TenantDataSource
from app.db.tenant.departments import Department, DepartmentClosure
from app.db.tenant.employees import Employee, EmployeeType
from app.db.tenant.object_grants import (
    ObjectGrant,
    ObjectGrantAccessLevel,
    ObjectGrantGranteeType,
    ObjectGrantObjectType,
)
from app.db.tenant.rbac import (
    EmployeeRoleAssignment,
    PermissionCatalog,
    PermissionCatalogStatus,
    Role,
    RolePermission,
    TenantDataScopeType,
)
from app.modules.analysis.evidence import Receipt, binding, open_evidence
from app.modules.analysis.market_baseline import (
    GOLDEN_SEED,
    _closed_form_scale_truth,
    _current_analysis_config_limits,
    _current_rss_mb,
    _hardware_snapshot,
    benchmark_result_to_dict,
    run_cancellation_probe,
)
from app.modules.analysis.migration_preflight import (
    PermissionBaselineExpectation,
    compare_permission_baseline,
    inspect_tenant_analysis_inventory,
)
from app.modules.analysis.schemas import DatasetDefinition
from app.modules.analysis.validation import external_view
from app.tenancy.backup import (
    dump_database,
    load_and_verify_dump_manifest,
    read_database_alembic_revision,
    restore_dump_into_new_database,
)
from app.tenancy.migration_engine import create_migration_sync_engine
from app.tenancy.migrator import TenantMigrationOutcome, migrate_tenant
from app.tenancy.naming import tenant_identity_marker
from app.tenancy.schema_version import (
    DEFAULT_ALEMBIC_INI,
    PLATFORM_ALEMBIC_SECTION,
    TENANT_ALEMBIC_SECTION,
    get_migration_head,
    load_alembic_config,
)

_CHUNK_ROWS = 1_000_000
_PRE_UPGRADE_REVISION = "ade912340010"


@dataclass(frozen=True, slots=True)
class PathBenchmarkMetrics:
    """单条执行路径在指定行数规模下的耗时、内存、溢出与闭式真值核对结果。"""

    path_name: str
    rows_input: int
    deduplicated_rows: int
    expected_deduplicated_rows: int
    joined_matched_rows: int
    group_count: int
    record_avg_price: float
    expected_record_avg_price: float
    equal_weight_store_avg_price: float
    expected_equal_weight_store_avg_price: float
    truth_verified: bool
    timings_seconds: dict[str, float]
    peak_rss_mb: float
    spilled_to_disk: bool
    spill_bytes_peak: int


@dataclass(frozen=True, slots=True)
class ConcurrencyWorkerResult:
    """并发子进程单 worker 执行观测。"""

    worker_index: int
    elapsed_seconds: float
    peak_rss_mb: float
    truth_verified: bool


@dataclass(frozen=True, slots=True)
class ConcurrencyProbeReport:
    """多并发进程同时读取 Parquet 并执行去重/关联/双分支均价的实测结果。"""

    rows_input: int
    concurrency: int
    wall_clock_seconds: float
    all_workers_verified: bool
    workers: tuple[ConcurrencyWorkerResult, ...]


@dataclass(frozen=True, slots=True)
class MigrationAndRestoreDrillReport:
    """旧外表防放宽升级迁移与单租户恢复复演核对结果。"""

    passed: bool
    upgraded_revision: str
    restored_revision: str
    normal_dataset_status: str
    normal_dataset_row_scope_mode: str
    ambiguous_dataset_status: str
    ambiguous_dataset_blocked: bool
    ambiguous_denied_reason: str | None
    pre_upgrade_auth_revision: int
    post_upgrade_auth_revision: int
    old_credential_invalidated: bool
    upgraded_a_dept_rows: int
    upgraded_a_dept_sum: float
    upgraded_baseline_passed: bool
    restored_manifest_sha256: str
    restored_dump_size_bytes: int
    restored_a_dept_rows: int
    restored_a_dept_sum: float
    restored_baseline_passed: bool
    restored_ambiguous_blocked: bool
    inventory_summary: dict[str, int]
    regressions: tuple[str, ...]


def _parse_scales(raw_scales: list[str]) -> list[int]:
    values: list[int] = []
    for token in raw_scales:
        for part in token.split(","):
            cleaned = part.strip().replace("_", "")
            if not cleaned:
                continue
            num = int(cleaned)
            if num < 10:
                raise ValueError(f"规模参数必须 >= 10，收到：{num}")
            values.append(num)
    if not values:
        raise ValueError("至少需要提供一个有效的 --scales 规模参数")
    return values


def _build_chunk_frame(
    start_idx: int,
    end_idx: int,
    *,
    unique_rows: int,
    seed: int,
    store_count: int,
) -> pl.DataFrame:
    """按与 market_baseline.generate_market_scale_frames 完全一致的公式向量化生成单个分块。"""
    half_stores = max(store_count // 2, 1)
    upper_stores = max(store_count - half_stores, 1)
    seed_offset = seed % 7

    pos = pl.int_range(start_idx, end_idx, eager=True, dtype=pl.Int64)
    is_unique = pos < unique_rows
    raw_df = pl.DataFrame({"pos": pos})
    cid = pl.when(is_unique).then(pl.col("pos")).otherwise(pl.col("pos") - unique_rows).alias("collect_id")
    batch = pl.when(is_unique).then(pl.lit("A")).otherwise(pl.lit("B")).alias("batch")

    c = pl.col("collect_id")
    slot = c % 3
    group_idx = c // 3
    low_store = ((group_idx * 2 + slot + seed_offset) % half_stores).cast(pl.Int32)
    high_store = (half_stores + ((group_idx + seed_offset) % upper_stores)).cast(pl.Int32)
    store_expr = pl.when(slot < 2).then(low_store).otherwise(high_store).alias("store_id")
    cycle_idx = (group_idx % 4).cast(pl.Float64)
    price_expr = pl.when(slot == 2).then(30.0 + cycle_idx * 0.5).otherwise(12.0 + cycle_idx * 0.5).alias("price")

    return (
        raw_df.lazy()
        .select(cid, batch)
        .with_columns(store_expr, price_expr, ((c % 5) + 1).cast(pl.Int16).alias("qty"))
        .with_columns(
            (pl.col("store_id") % 10).cast(pl.Int16).alias("city_code"),
            (pl.col("store_id") % 5).cast(pl.Int16).alias("brand_code"),
        )
        .select("collect_id", "batch", "store_id", "city_code", "brand_code", "price", "qty")
        .collect()
    )


def _generate_scale_files(
    work_dir: Path,
    rows_input: int,
    *,
    seed: int,
    duplicate_rate: float,
    store_count: int,
) -> tuple[Path, Path, Path, Path, dict[str, float | int], dict[str, float]]:
    """分块流式写出 Parquet 与 CSV 基准数据文件，避免 1000 万行阶段在内存中保留多份全量副本。"""
    dup_rows = int(rows_input * duplicate_rate)
    unique_rows = rows_input - dup_rows
    if dup_rows > unique_rows:
        dup_rows = unique_rows
        unique_rows = rows_input - dup_rows

    expected = _closed_form_scale_truth(unique_rows, seed=seed, store_count=store_count)

    stores_parquet = work_dir / "stores.parquet"
    stores_csv = work_dir / "stores.csv"
    facts_parquet_dir = work_dir / "facts_parquet"
    facts_parquet_dir.mkdir(parents=True, exist_ok=True)
    facts_csv = work_dir / "facts.csv"

    stores_df = pl.DataFrame(
        {
            "store_id": pl.int_range(0, store_count, eager=True, dtype=pl.Int32),
            "region_group": (pl.int_range(0, store_count, eager=True, dtype=pl.Int32) % 4).cast(pl.Int8),
            "tier": (pl.int_range(0, store_count, eager=True, dtype=pl.Int32) % 3).cast(pl.Int8),
        }
    )
    stores_df.write_parquet(stores_parquet)
    stores_df.write_csv(stores_csv)

    t_parquet_total = 0.0
    t_csv_total = 0.0
    chunk_idx = 0
    with facts_csv.open("wb") as csv_fh:
        for start in range(0, rows_input, _CHUNK_ROWS):
            end = min(start + _CHUNK_ROWS, rows_input)
            chunk = _build_chunk_frame(
                start,
                end,
                unique_rows=unique_rows,
                seed=seed,
                store_count=store_count,
            )
            t0 = time.perf_counter()
            chunk.write_parquet(facts_parquet_dir / f"part_{chunk_idx:04d}.parquet")
            t_parquet_total += time.perf_counter() - t0

            t1 = time.perf_counter()
            chunk.write_csv(csv_fh, include_header=(chunk_idx == 0))
            t_csv_total += time.perf_counter() - t1
            chunk_idx += 1

    return (
        facts_parquet_dir,
        facts_csv,
        stores_parquet,
        stores_csv,
        expected,
        {
            "write_parquet_seconds": round(t_parquet_total, 4),
            "write_csv_seconds": round(t_csv_total, 4),
        },
    )


def _check_truth(
    *,
    dedup_rows: int,
    matched_rows: int,
    record_avg: float,
    equal_avg: float,
    expected: dict[str, float | int],
) -> tuple[bool, int, float, float]:
    exp_dedup = int(expected["deduplicated_rows"])
    exp_rec = float(expected["record_avg_price"])
    exp_eq = float(expected["equal_weight_store_avg_price"])
    verified = (
        dedup_rows == exp_dedup
        and matched_rows == exp_dedup
        and abs(record_avg - exp_rec) < 1e-8
        and abs(equal_avg - exp_eq) < 1e-8
    )
    return verified, exp_dedup, exp_rec, exp_eq


def _benchmark_polars_file_path(
    *,
    path_name: str,
    rows_input: int,
    facts_lf: pl.LazyFrame,
    stores_lf: pl.LazyFrame,
    expected: dict[str, float | int],
    write_seconds: float,
) -> PathBenchmarkMetrics:
    t0 = time.perf_counter()
    deduped = facts_lf.unique(subset=["collect_id"], keep="first")
    joined = deduped.join(stores_lf, on="store_id", how="left", validate="m:1")
    materialized = joined.collect()
    t_dedup_join = time.perf_counter() - t0

    t1 = time.perf_counter()
    record_agg = (
        materialized.lazy()
        .select(
            pl.len().alias("rows"),
            pl.col("region_group").is_not_null().sum().alias("matched_rows"),
            pl.col("price").mean().alias("record_avg_price"),
        )
        .collect()
    )
    grouped = (
        materialized.lazy()
        .group_by(["region_group", "brand_code"])
        .agg(pl.col("price").mean().alias("avg_price"), pl.len().alias("cnt"))
        .collect()
    )
    t_branch1 = time.perf_counter() - t1

    t2 = time.perf_counter()
    equal_agg = (
        materialized.lazy()
        .group_by("store_id")
        .agg(pl.col("price").mean().alias("store_avg_price"))
        .select(pl.col("store_avg_price").mean().alias("equal_weight_avg"))
        .collect()
    )
    t_branch2 = time.perf_counter() - t2

    dedup_rows = int(record_agg["rows"][0])
    matched_rows = int(record_agg["matched_rows"][0])
    record_avg = float(record_agg["record_avg_price"][0])
    equal_avg = float(equal_agg["equal_weight_avg"][0])
    verified, exp_dedup, exp_rec, exp_eq = _check_truth(
        dedup_rows=dedup_rows,
        matched_rows=matched_rows,
        record_avg=record_avg,
        equal_avg=equal_avg,
        expected=expected,
    )
    return PathBenchmarkMetrics(
        path_name=path_name,
        rows_input=rows_input,
        deduplicated_rows=dedup_rows,
        expected_deduplicated_rows=exp_dedup,
        joined_matched_rows=matched_rows,
        group_count=grouped.height,
        record_avg_price=round(record_avg, 9),
        expected_record_avg_price=round(exp_rec, 9),
        equal_weight_store_avg_price=round(equal_avg, 9),
        expected_equal_weight_store_avg_price=round(exp_eq, 9),
        truth_verified=verified,
        timings_seconds={
            "write_file": write_seconds,
            "dedup_and_join": round(t_dedup_join, 4),
            "record_branch_and_groupby": round(t_branch1, 4),
            "store_equal_weight_branch": round(t_branch2, 4),
            "compute_total": round(t_dedup_join + t_branch1 + t_branch2, 4),
        },
        peak_rss_mb=_current_rss_mb(),
        spilled_to_disk=False,
        spill_bytes_peak=0,
    )


def _dir_size_bytes(directory: Path) -> int:
    total = 0
    if not directory.exists():
        return 0
    for entry in directory.rglob("*"):
        if entry.is_file():
            with contextlib.suppress(OSError):
                total += entry.stat().st_size
    return total


def _benchmark_duckdb_parquet_spill_path(
    *,
    rows_input: int,
    facts_parquet_dir: Path,
    stores_parquet: Path,
    expected: dict[str, float | int],
    memory_limit_mb: int,
) -> PathBenchmarkMetrics:
    """使用 DuckDB 扫描 Parquet 并显式配置内存上限与临时溢出目录，实测峰值溢出字节数。"""
    spill_dir = Path(tempfile.mkdtemp(prefix="p110_duckdb_spill_"))
    stop_monitor = threading.Event()
    peak_spill = [0]

    def _poll_spill() -> None:
        while not stop_monitor.is_set():
            size = _dir_size_bytes(spill_dir)
            if size > peak_spill[0]:
                peak_spill[0] = size
            stop_monitor.wait(0.05)

    monitor = threading.Thread(target=_poll_spill, daemon=True)
    monitor.start()
    conn = duckdb.connect(":memory:")
    try:
        escaped_spill = str(spill_dir).replace("'", "''")
        escaped_facts = str(facts_parquet_dir / "*.parquet").replace("'", "''")
        escaped_stores = str(stores_parquet).replace("'", "''")
        conn.execute(f"SET temp_directory = '{escaped_spill}'")
        conn.execute(f"SET memory_limit = '{memory_limit_mb}MB'")
        conn.execute("SET preserve_insertion_order = false")

        t0 = time.perf_counter()
        # 校验维表连接键唯一性（m:1 防放大）
        dup_store_keys = conn.execute(
            f"SELECT COUNT(*) - COUNT(DISTINCT store_id) FROM read_parquet('{escaped_stores}')"
        ).fetchone()
        if dup_store_keys is None or int(dup_store_keys[0]) != 0:
            raise RuntimeError("维表门店键不唯一，m:1 校验失败")

        conn.execute(
            f"""
            CREATE TEMP TABLE dedup_joined AS
            WITH dedup AS (
                SELECT collect_id, store_id, brand_code, price
                FROM read_parquet('{escaped_facts}')
                QUALIFY row_number() OVER (PARTITION BY collect_id ORDER BY batch) = 1
            )
            SELECT d.collect_id, d.store_id, d.brand_code, d.price, s.region_group
            FROM dedup d
            LEFT JOIN read_parquet('{escaped_stores}') s ON d.store_id = s.store_id
            """
        )
        t_dedup_join = time.perf_counter() - t0

        t1 = time.perf_counter()
        rec_row = conn.execute(
            """
            SELECT COUNT(*)::BIGINT, COUNT(region_group)::BIGINT, AVG(price)::DOUBLE
            FROM dedup_joined
            """
        ).fetchone()
        grp_row = conn.execute(
            """
            SELECT COUNT(*)::BIGINT FROM (
                SELECT region_group, brand_code, AVG(price), COUNT(*)
                FROM dedup_joined
                GROUP BY region_group, brand_code
            ) t
            """
        ).fetchone()
        t_branch1 = time.perf_counter() - t1

        t2 = time.perf_counter()
        eq_row = conn.execute(
            """
            SELECT AVG(store_avg)::DOUBLE FROM (
                SELECT store_id, AVG(price) AS store_avg
                FROM dedup_joined
                GROUP BY store_id
            ) t
            """
        ).fetchone()
        t_branch2 = time.perf_counter() - t2

        if rec_row is None or grp_row is None or eq_row is None:
            raise RuntimeError("DuckDB 基准聚合未返回结果")
        dedup_rows = int(rec_row[0])
        matched_rows = int(rec_row[1])
        record_avg = float(rec_row[2])
        group_count = int(grp_row[0])
        equal_avg = float(eq_row[0])
        verified, exp_dedup, exp_rec, exp_eq = _check_truth(
            dedup_rows=dedup_rows,
            matched_rows=matched_rows,
            record_avg=record_avg,
            equal_avg=equal_avg,
            expected=expected,
        )
        final_spill = max(peak_spill[0], _dir_size_bytes(spill_dir))
        return PathBenchmarkMetrics(
            path_name=f"parquet_duckdb_mem{memory_limit_mb}mb",
            rows_input=rows_input,
            deduplicated_rows=dedup_rows,
            expected_deduplicated_rows=exp_dedup,
            joined_matched_rows=matched_rows,
            group_count=group_count,
            record_avg_price=round(record_avg, 9),
            expected_record_avg_price=round(exp_rec, 9),
            equal_weight_store_avg_price=round(equal_avg, 9),
            expected_equal_weight_store_avg_price=round(exp_eq, 9),
            truth_verified=verified,
            timings_seconds={
                "dedup_and_join": round(t_dedup_join, 4),
                "record_branch_and_groupby": round(t_branch1, 4),
                "store_equal_weight_branch": round(t_branch2, 4),
                "compute_total": round(t_dedup_join + t_branch1 + t_branch2, 4),
            },
            peak_rss_mb=_current_rss_mb(),
            spilled_to_disk=final_spill > 0,
            spill_bytes_peak=final_spill,
        )
    finally:
        stop_monitor.set()
        monitor.join(timeout=2.0)
        conn.close()
        shutil.rmtree(spill_dir, ignore_errors=True)


def _psycopg_dsn_from_sa_url(url: URL) -> str:
    """将 SQLAlchemy PostgreSQL URL 转换为 psycopg3 原生连接串（仅供内部连接，绝不打印）。"""
    clean = url.set(drivername="postgresql")
    return clean.render_as_string(hide_password=False)


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _drop_pg_database(admin_url: URL, db_name: str) -> None:
    admin_engine = create_engine(admin_url.set(database="postgres"), poolclass=NullPool)
    try:
        with admin_engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            conn.execute(
                sa.text(
                    "SELECT pg_terminate_backend(pid) "
                    "FROM pg_stat_activity "
                    "WHERE datname = :db AND pid <> pg_backend_pid()"
                ),
                {"db": db_name},
            )
            conn.execute(sa.text(f"DROP DATABASE IF EXISTS {_quote_ident(db_name)}"))
    finally:
        admin_engine.dispose()


@contextlib.contextmanager
def _temporary_pg_database(
    admin_url: URL,
    *,
    db_name: str,
    comment: str | None = None,
) -> Generator[URL]:
    admin_engine = create_engine(admin_url.set(database="postgres"), poolclass=NullPool)
    quoted = _quote_ident(db_name)
    try:
        with admin_engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            conn.execute(sa.text(f"CREATE DATABASE {quoted} ENCODING 'UTF8'"))
            if comment is not None:
                escaped_comment = comment.replace("'", "''")
                conn.execute(sa.text(f"COMMENT ON DATABASE {quoted} IS '{escaped_comment}'"))
    finally:
        admin_engine.dispose()

    try:
        yield admin_url.set(database=db_name)
    finally:
        _drop_pg_database(admin_url, db_name)


def _benchmark_pg18_external_path(
    *,
    admin_url: URL,
    rows_input: int,
    facts_csv: Path,
    stores_csv: Path,
    expected: dict[str, float | int],
) -> PathBenchmarkMetrics:
    """在真实 PG18 临时外部业务库中批量载入 CSV 并执行只读去重/关联/双分支均价查询。"""
    ext_db_name = f"ext_p110_bench_{uuid4().hex[:8]}"
    with _temporary_pg_database(admin_url, db_name=ext_db_name) as ext_url:
        dsn = _psycopg_dsn_from_sa_url(ext_url)
        with psycopg.connect(dsn, autocommit=False) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    CREATE UNLOGGED TABLE market_stores (
                        store_id INTEGER PRIMARY KEY,
                        region_group SMALLINT NOT NULL,
                        tier SMALLINT NOT NULL
                    );
                    CREATE UNLOGGED TABLE market_facts (
                        collect_id BIGINT NOT NULL,
                        batch TEXT NOT NULL,
                        store_id INTEGER NOT NULL,
                        city_code SMALLINT NOT NULL,
                        brand_code SMALLINT NOT NULL,
                        price DOUBLE PRECISION NOT NULL,
                        qty SMALLINT NOT NULL
                    );
                    """
                )
                t0 = time.perf_counter()
                with (
                    stores_csv.open("rb") as sf,
                    cur.copy("COPY market_stores FROM STDIN WITH (FORMAT csv, HEADER true)") as copy_s,
                ):
                    while chunk := sf.read(1024 * 1024):
                        copy_s.write(chunk)
                with (
                    facts_csv.open("rb") as ff,
                    cur.copy("COPY market_facts FROM STDIN WITH (FORMAT csv, HEADER true)") as copy_f,
                ):
                    while chunk := ff.read(1024 * 1024):
                        copy_f.write(chunk)
                conn.commit()
                t_load = time.perf_counter() - t0

            # 只读事务执行全链路去重 + 门店左关联 + 双分支均价与区域分组（含外部临时文件统计）
            conn.read_only = True
            with conn.cursor() as cur:
                cur.execute("SELECT temp_bytes FROM pg_stat_database WHERE datname = current_database()")
                temp_before_row = cur.fetchone()
                temp_before = int(temp_before_row[0]) if temp_before_row and temp_before_row[0] is not None else 0

                t1 = time.perf_counter()
                cur.execute(
                    """
                    WITH dedup AS (
                        SELECT DISTINCT ON (collect_id)
                            collect_id, store_id, brand_code, price
                        FROM market_facts
                        ORDER BY collect_id, batch
                    ),
                    joined AS (
                        SELECT d.collect_id, d.store_id, d.brand_code, d.price, s.region_group
                        FROM dedup d
                        LEFT JOIN market_stores s ON d.store_id = s.store_id
                    ),
                    rec_stats AS (
                        SELECT
                            COUNT(*)::BIGINT AS dedup_rows,
                            COUNT(region_group)::BIGINT AS matched_rows,
                            AVG(price)::DOUBLE PRECISION AS record_avg
                        FROM joined
                    ),
                    grp_stats AS (
                        SELECT COUNT(*)::BIGINT AS grp_cnt FROM (
                            SELECT region_group, brand_code, AVG(price), COUNT(*)
                            FROM joined
                            GROUP BY region_group, brand_code
                        ) g
                    ),
                    eq_stats AS (
                        SELECT AVG(store_avg)::DOUBLE PRECISION AS equal_avg FROM (
                            SELECT store_id, AVG(price) AS store_avg
                            FROM joined
                            GROUP BY store_id
                        ) st
                    )
                    SELECT
                        r.dedup_rows,
                        r.matched_rows,
                        r.record_avg,
                        g.grp_cnt,
                        e.equal_avg
                    FROM rec_stats r
                    CROSS JOIN grp_stats g
                    CROSS JOIN eq_stats e
                    """
                )
                row = cur.fetchone()
                t_query = time.perf_counter() - t1

                cur.execute("SELECT temp_bytes FROM pg_stat_database WHERE datname = current_database()")
                temp_after_row = cur.fetchone()
                temp_after = int(temp_after_row[0]) if temp_after_row and temp_after_row[0] is not None else temp_before
            conn.commit()

        assert row is not None
        dedup_rows = int(row[0])
        matched_rows = int(row[1])
        record_avg = float(row[2])
        group_count = int(row[3])
        equal_avg = float(row[4])
        spill_delta = max(0, temp_after - temp_before)
        verified, exp_dedup, exp_rec, exp_eq = _check_truth(
            dedup_rows=dedup_rows,
            matched_rows=matched_rows,
            record_avg=record_avg,
            equal_avg=equal_avg,
            expected=expected,
        )
        return PathBenchmarkMetrics(
            path_name="pg18_external_table",
            rows_input=rows_input,
            deduplicated_rows=dedup_rows,
            expected_deduplicated_rows=exp_dedup,
            joined_matched_rows=matched_rows,
            group_count=group_count,
            record_avg_price=round(record_avg, 9),
            expected_record_avg_price=round(exp_rec, 9),
            equal_weight_store_avg_price=round(equal_avg, 9),
            expected_equal_weight_store_avg_price=round(exp_eq, 9),
            truth_verified=verified,
            timings_seconds={
                "copy_load": round(t_load, 4),
                "readonly_dedup_join_dual_branch_query": round(t_query, 4),
                "compute_total": round(t_query, 4),
            },
            peak_rss_mb=_current_rss_mb(),
            spilled_to_disk=spill_delta > 0,
            spill_bytes_peak=spill_delta,
        )


def _concurrency_worker_entry(
    worker_index: int,
    facts_glob: str,
    stores_path: str,
    expected: dict[str, float | int],
    result_queue: Any,  # noqa: ANN401
) -> None:
    t0 = time.perf_counter()
    deduped = pl.scan_parquet(facts_glob).unique(subset=["collect_id"], keep="first")
    joined = deduped.join(pl.scan_parquet(stores_path), on="store_id", how="left", validate="m:1").collect()
    rec = (
        joined.lazy()
        .select(
            pl.len().alias("rows"),
            pl.col("region_group").is_not_null().sum().alias("matched_rows"),
            pl.col("price").mean().alias("record_avg_price"),
        )
        .collect()
    )
    eq = (
        joined.lazy()
        .group_by("store_id")
        .agg(pl.col("price").mean().alias("store_avg_price"))
        .select(pl.col("store_avg_price").mean().alias("equal_weight_avg"))
        .collect()
    )
    elapsed = time.perf_counter() - t0
    verified, _, _, _ = _check_truth(
        dedup_rows=int(rec["rows"][0]),
        matched_rows=int(rec["matched_rows"][0]),
        record_avg=float(rec["record_avg_price"][0]),
        equal_avg=float(eq["equal_weight_avg"][0]),
        expected=expected,
    )
    result_queue.put(
        {
            "worker_index": worker_index,
            "elapsed_seconds": round(elapsed, 4),
            "peak_rss_mb": _current_rss_mb(),
            "truth_verified": verified,
        }
    )


def _run_concurrency_probe(
    *,
    rows_input: int,
    facts_parquet_dir: Path,
    stores_parquet: Path,
    expected: dict[str, float | int],
    concurrency: int,
) -> ConcurrencyProbeReport:
    ctx = multiprocessing.get_context("spawn")
    queue = ctx.Queue()
    facts_glob = str(facts_parquet_dir / "*.parquet")
    stores_str = str(stores_parquet)
    procs = [
        ctx.Process(
            target=_concurrency_worker_entry,
            args=(idx, facts_glob, stores_str, expected, queue),
        )
        for idx in range(concurrency)
    ]
    t0 = time.perf_counter()
    for proc in procs:
        proc.start()
    raw_results: list[dict[str, Any]] = []
    try:
        raw_results.extend(queue.get(timeout=300) for _ in range(concurrency))
        for proc in procs:
            proc.join(timeout=30)
    finally:
        for proc in procs:
            if proc.is_alive():
                proc.kill()
                proc.join(timeout=5)
    wall = time.perf_counter() - t0
    workers = tuple(
        ConcurrencyWorkerResult(
            worker_index=int(item["worker_index"]),
            elapsed_seconds=float(item["elapsed_seconds"]),
            peak_rss_mb=float(item["peak_rss_mb"]),
            truth_verified=bool(item["truth_verified"]),
        )
        for item in sorted(raw_results, key=lambda r: int(r["worker_index"]))
    )
    return ConcurrencyProbeReport(
        rows_input=rows_input,
        concurrency=concurrency,
        wall_clock_seconds=round(wall, 4),
        all_workers_verified=len(workers) == concurrency and all(w.truth_verified for w in workers),
        workers=workers,
    )


def _run_scale_benchmarks(
    *,
    scales: list[int],
    seed: int,
    duplicate_rate: float,
    store_count: int,
    concurrency: int,
    duckdb_memory_limit_mb: int,
    admin_url: URL | None,
    skip_pg_benchmark: bool,
    skip_cancellation: bool,
) -> dict[str, Any]:
    scale_reports: list[dict[str, Any]] = []
    concurrency_report: ConcurrencyProbeReport | None = None
    all_verified = True

    for idx, rows_input in enumerate(scales):
        tmp_dir = Path(tempfile.mkdtemp(prefix=f"p110_scale_{rows_input}_"))
        try:
            facts_pq_dir, facts_csv, stores_pq, stores_csv, expected, write_timings = _generate_scale_files(
                tmp_dir,
                rows_input,
                seed=seed,
                duplicate_rate=duplicate_rate,
                store_count=store_count,
            )
            paths: list[PathBenchmarkMetrics] = []

            # 1. Parquet 文件路径（Polars Lazy）
            paths.append(
                _benchmark_polars_file_path(
                    path_name="parquet_polars_lazy",
                    rows_input=rows_input,
                    facts_lf=pl.scan_parquet(str(facts_pq_dir / "*.parquet")),
                    stores_lf=pl.scan_parquet(stores_pq),
                    expected=expected,
                    write_seconds=write_timings["write_parquet_seconds"],
                )
            )

            # 2. CSV 文件路径（Polars Lazy）
            paths.append(
                _benchmark_polars_file_path(
                    path_name="csv_polars_lazy",
                    rows_input=rows_input,
                    facts_lf=pl.scan_csv(facts_csv),
                    stores_lf=pl.scan_csv(stores_csv),
                    expected=expected,
                    write_seconds=write_timings["write_csv_seconds"],
                )
            )

            # 3. Parquet + DuckDB 内存上限与溢出目录监控路径
            paths.append(
                _benchmark_duckdb_parquet_spill_path(
                    rows_input=rows_input,
                    facts_parquet_dir=facts_pq_dir,
                    stores_parquet=stores_pq,
                    expected=expected,
                    memory_limit_mb=duckdb_memory_limit_mb,
                )
            )

            # 4. 真实 PG18 外部业务表路径
            if admin_url is not None and not skip_pg_benchmark:
                paths.append(
                    _benchmark_pg18_external_path(
                        admin_url=admin_url,
                        rows_input=rows_input,
                        facts_csv=facts_csv,
                        stores_csv=stores_csv,
                        expected=expected,
                    )
                )

            if idx == 0 and concurrency > 1:
                concurrency_report = _run_concurrency_probe(
                    rows_input=rows_input,
                    facts_parquet_dir=facts_pq_dir,
                    stores_parquet=stores_pq,
                    expected=expected,
                    concurrency=concurrency,
                )
                all_verified = all_verified and concurrency_report.all_workers_verified

            scale_ok = all(p.truth_verified for p in paths)
            all_verified = all_verified and scale_ok
            scale_reports.append(
                {
                    "rows_input": rows_input,
                    "seed": seed,
                    "duplicate_rate": duplicate_rate,
                    "store_count": store_count,
                    "all_paths_verified": scale_ok,
                    "paths": [asdict(p) for p in paths],
                }
            )
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    cancel_dict: dict[str, Any] | None = None
    if not skip_cancellation:
        cancel_rows = min(max(scales), 500_000)
        cancel_res = run_cancellation_probe(rows_input=cancel_rows)
        cancel_dict = benchmark_result_to_dict(cancel_res)
        all_verified = all_verified and bool(cancel_res.terminated_cleanly)

    return {
        "passed": all_verified,
        "hardware": _hardware_snapshot(),
        "current_config_limits": _current_analysis_config_limits(),
        "scales": scale_reports,
        "concurrency_probe": asdict(concurrency_report) if concurrency_report is not None else None,
        "cancellation_probe": cancel_dict,
    }


def _to_async_url(url: URL) -> str:
    return url.set(drivername="postgresql+psycopg").render_as_string(hide_password=False)


def _seed_pre_upgrade_rbac(
    sync_url: str,
    *,
    employee_id: UUID,
    department_id: UUID,
    permission_codes: list[str],
) -> None:
    """在升级前租户库写入最小权限目录与 A 部门读角色（不引用任何受控表名字符串）。"""
    eng = create_engine(sync_url, poolclass=NullPool)
    try:
        with eng.begin() as conn:
            existing_codes = set(conn.scalars(select(PermissionCatalog.code)).all())
            missing_rows = [
                {
                    "code": code,
                    "module": code.split(":", 1)[0],
                    "name": code,
                    "status": PermissionCatalogStatus.ACTIVE.value,
                }
                for code in list_permission_codes(scope=PermissionScope.TENANT)
                if code not in existing_codes
            ]
            if missing_rows:
                conn.execute(sa.insert(PermissionCatalog).values(missing_rows))

            role_id = uuid4()
            conn.execute(
                sa.insert(Role).values(
                    id=role_id,
                    code=f"drill_role_{uuid4().hex[:8]}",
                    name="迁移复演部门分析师",
                    is_builtin=False,
                    data_scope_type=TenantDataScopeType.DEPARTMENT.value,
                    version=1,
                )
            )
            conn.execute(
                sa.insert(RolePermission).values(
                    [{"role_id": role_id, "permission_code": code} for code in permission_codes]
                )
            )
            conn.execute(
                sa.insert(EmployeeRoleAssignment).values(
                    id=uuid4(),
                    employee_id=employee_id,
                    role_id=role_id,
                    department_id=department_id,
                )
            )
    finally:
        eng.dispose()


async def _verify_tenant_db_ab_isolation(
    *,
    tenant_db_url: URL,
    admin_url_str: str,
    tenant_id: UUID,
    emp_a_id: UUID,
    emp_a_account: UUID,
    dept_a: UUID,
    ds_ab_id: UUID,
    ds_ambiguous_id: UUID,
    box: SecretBox,
    enc_key: str,
    storage_root: Path,
) -> tuple[
    int,
    float,
    bool,
    bool,
    str | None,
    dict[str, int],
    int,
    str,
    str,
    str,
    tuple[str, ...],
]:
    """针对指定租户库（升级后库或单租户恢复库）执行完整防放宽与真实外表取数校验。"""
    async_engine = create_async_engine(_to_async_url(tenant_db_url), poolclass=NullPool)
    try:
        sf = async_sessionmaker(async_engine, expire_on_commit=False)
        async with sf() as session:
            inventory = await inspect_tenant_analysis_inventory(session)
            ds_ab = await session.get(AnalysisDataset, ds_ab_id)
            ds_amb = await session.get(AnalysisDataset, ds_ambiguous_id)
            if ds_ab is None or ds_amb is None:
                raise RuntimeError("迁移或恢复库中缺少演练数据集")

            ab_policies = (
                await session.scalars(select(AnalysisDatasetPolicy).where(AnalysisDatasetPolicy.dataset_id == ds_ab_id))
            ).all()
            if len(ab_policies) != 1:
                raise RuntimeError(f"正常旧外表迁移策略数量异常：{len(ab_policies)}")
            ab_row_scope_mode = ab_policies[0].row_scope_mode

            plan_perms = frozenset({ANALYSIS_DATASET_READ, ORG_DEPARTMENT_READ})
            grants = await load_tenant_grants(
                session,
                tenant_id=tenant_id,
                employee_id=emp_a_id,
                plan_permissions=plan_perms,
            )
            ctx = TenantContext(
                tenant_id=tenant_id,
                tenant_code="p110_drill",
                tenant_name="迁移复演租户",
                account_id=emp_a_account,
                employee_id=emp_a_id,
                session_id=None,
                session_version=1,
                plan_permissions=plan_perms,
                request_id="req-p110-drill",
                grants=grants,
            )

            amb_access = await evaluate_dataset_access(
                session,
                ctx=ctx,
                dataset=ds_amb,
                required_operation="run",
                all_columns=("brand", "price"),
            )
            ab_access = await evaluate_dataset_access(
                session,
                ctx=ctx,
                dataset=ds_ab,
                required_operation="run",
                all_columns=("brand", "price"),
            )
            if not ab_access.allowed or not ab_access.requires_department_domain:
                raise RuntimeError("正常旧外表等效迁移后未能保持按部门域授权访问")

            parsed_def = DatasetDefinition.model_validate(ds_ab.definition)
            if parsed_def.external is None:
                raise RuntimeError("正常旧外表定义缺失 external 绑定")

            settings = Settings(
                platform_database_url=SecretStr(admin_url_str),
                token_signing_key=SecretStr(secrets.token_hex(32)),
                config_encryption_key=SecretStr(enc_key),
                app_env=AppEnv.TEST,
                file_storage_root=storage_root,
            )
            with bind_config_store(ConfigStore.create_defaults_store(secret_box=box)):
                frame, allowed_depts = await external_view(
                    ctx,
                    session,
                    parsed_def.external,
                    box,
                    settings,
                    policy_access=ab_access,
                    dataset_id=ds_ab.id,
                )
            sum_price_raw = frame["price"].sum()
            total_val = float(cast(float | int, sum_price_raw)) if sum_price_raw is not None else 0.0

            baseline_before = [
                PermissionBaselineExpectation(
                    actor_id=str(emp_a_id),
                    dataset_id=str(ds_ab_id),
                    allowed_department_ids=frozenset({str(dept_a)}),
                    visible_row_count=2,
                    total_measure_value=30.0,
                )
            ]
            baseline_after = [
                PermissionBaselineExpectation(
                    actor_id=str(emp_a_id),
                    dataset_id=str(ds_ab_id),
                    allowed_department_ids=allowed_depts,
                    visible_row_count=frame.height,
                    total_measure_value=total_val,
                )
            ]
            cmp = compare_permission_baseline(baseline_before, baseline_after)
            return (
                frame.height,
                round(total_val, 6),
                cmp.passed,
                not amb_access.allowed,
                amb_access.denied_reason,
                inventory.summary,
                grants.policy_version,
                ds_ab.scope_migration_status,
                ab_row_scope_mode,
                ds_amb.scope_migration_status,
                cmp.regressions,
            )
    finally:
        await async_engine.dispose()


async def _run_migration_and_restore_drill(admin_url: URL) -> MigrationAndRestoreDrillReport:
    """端到端复演：旧库(ade912340010) A/B 外表升级到 head，校验防放宽、旧凭据失效与单租户恢复。"""
    tenant_id = uuid4()
    tenant_marker = tenant_identity_marker(tenant_id)
    suffix = uuid4().hex[:8]
    tenant_code = f"p110_mig_{suffix}"
    tenant_db_name = f"tenant_p110_mig_{suffix}"
    plat_db_name = f"plat_p110_mig_{suffix}"
    restored_db_name = f"tenant_p110_rst_{suffix}"
    ext_db_name = f"ext_p110_mig_{suffix}"

    enc_key = generate_encryption_key()
    box = SecretBox(enc_key)
    admin_url_str = admin_url.render_as_string(hide_password=False)
    dump_tmp_dir = Path(tempfile.mkdtemp(prefix="p110_restore_drill_"))

    try:
        with (
            _temporary_pg_database(admin_url, db_name=plat_db_name) as plat_url,
            _temporary_pg_database(admin_url, db_name=tenant_db_name, comment=tenant_marker) as tenant_url,
            _temporary_pg_database(admin_url, db_name=ext_db_name) as ext_url,
        ):
            plat_sync_str = plat_url.render_as_string(hide_password=False)
            tenant_sync_str = tenant_url.render_as_string(hide_password=False)
            # 1. 初始化临时平台库至 head，并将演练租户库迁移至升级前版本 ade912340010
            plat_cfg = load_alembic_config(DEFAULT_ALEMBIC_INI, ini_section=PLATFORM_ALEMBIC_SECTION)
            plat_sync_engine = create_migration_sync_engine(plat_sync_str)
            try:
                with plat_sync_engine.connect() as conn:
                    plat_cfg.attributes["connection"] = conn
                    command.upgrade(plat_cfg, "head")
                    conn.commit()
            finally:
                plat_sync_engine.dispose()

            cfg = load_alembic_config(DEFAULT_ALEMBIC_INI, ini_section=TENANT_ALEMBIC_SECTION)
            sync_engine = create_migration_sync_engine(tenant_sync_str)
            try:
                with sync_engine.connect() as conn:
                    cfg.attributes["connection"] = conn
                    command.upgrade(cfg, _PRE_UPGRADE_REVISION)
                    conn.commit()
            finally:
                sync_engine.dispose()

            root_dept = uuid4()
            dept_a = uuid4()
            dept_b = uuid4()
            deleted_dept = uuid4()
            emp_a_id = uuid4()
            emp_a_account = uuid4()
            src_ok_id = uuid4()
            src_disabled_id = uuid4()
            ds_ab_id = uuid4()
            ds_ambiguous_id = uuid4()
            canvas_id = uuid4()

            # 2. 在外部 PG18 库写入 A 部门（2 行合计 30）与 B 部门（1 行 90）数据
            ext_engine = create_engine(ext_url, poolclass=NullPool)
            try:
                with ext_engine.begin() as conn:
                    conn.exec_driver_sql(
                        "CREATE TABLE ab_quotes ("
                        "dept_id TEXT NOT NULL, "
                        "brand TEXT NOT NULL, "
                        "price NUMERIC(10, 2) NOT NULL)"
                    )
                    conn.exec_driver_sql(
                        "INSERT INTO ab_quotes (dept_id, brand, price) VALUES "
                        f"('{dept_a}', '星辰', 10.0), "
                        f"('{dept_a}', '星辰', 20.0), "
                        f"('{dept_b}', '星辰', 90.0)"
                    )
            finally:
                ext_engine.dispose()

            biz_host = ext_url.host or "127.0.0.1"
            biz_port = ext_url.port or 5432
            biz_user = ext_url.username or "postgres"
            biz_pass = ext_url.password or ""

            # 3. 写入升级前组织树、部门闭包、A 部门员工、外部数据源、正常旧外表与歧义旧外表
            pre_engine = create_engine(tenant_sync_str, poolclass=NullPool)
            try:
                with pre_engine.begin() as conn:
                    conn.execute(sa.insert(Department).values(id=root_dept, name="总部", sort_order=0, version=1))
                    conn.execute(
                        sa.insert(Department).values(
                            [
                                {"id": dept_a, "parent_id": root_dept, "name": "A部门", "sort_order": 1, "version": 1},
                                {"id": dept_b, "parent_id": root_dept, "name": "B部门", "sort_order": 2, "version": 1},
                            ]
                        )
                    )
                    conn.execute(
                        sa.insert(DepartmentClosure).values(
                            [
                                {"ancestor_id": root_dept, "descendant_id": root_dept, "depth": 0},
                                {"ancestor_id": dept_a, "descendant_id": dept_a, "depth": 0},
                                {"ancestor_id": root_dept, "descendant_id": dept_a, "depth": 1},
                                {"ancestor_id": dept_b, "descendant_id": dept_b, "depth": 0},
                                {"ancestor_id": root_dept, "descendant_id": dept_b, "depth": 1},
                            ]
                        )
                    )
                    conn.execute(
                        sa.insert(Employee).values(
                            id=emp_a_id,
                            account_id=emp_a_account,
                            employee_no="A001",
                            display_name="A部门分析师",
                            employee_type=EmployeeType.MEMBER.value,
                            primary_department_id=dept_a,
                            version=1,
                        )
                    )
                    enc_pwd_ok = box.encrypt(
                        biz_pass,
                        aad=build_secret_aad(scope="tenant", key="data_source:ab_ro", tenant_id=tenant_id),
                    )
                    enc_pwd_disabled = box.encrypt(
                        biz_pass,
                        aad=build_secret_aad(scope="tenant", key="data_source:ab_disabled", tenant_id=tenant_id),
                    )
                    conn.execute(
                        sa.insert(TenantDataSource).values(
                            [
                                {
                                    "id": src_ok_id,
                                    "code": "ab_ro",
                                    "name": "AB外部业务库",
                                    "db_kind": DataSourceDbKind.POSTGRESQL.value,
                                    "host": biz_host,
                                    "port": biz_port,
                                    "database_name": ext_db_name,
                                    "schema_name": "public",
                                    "username": biz_user,
                                    "encrypted_password": enc_pwd_ok,
                                    "password_last4": biz_pass[-4:] if biz_pass else "none",
                                    "ssl_mode": DataSourceSslMode.DISABLE.value,
                                    "allowed_tables": ["ab_quotes"],
                                    "status": DataSourceStatus.ENABLED.value,
                                    "created_by_employee_id": emp_a_id,
                                    "version": 1,
                                },
                                {
                                    "id": src_disabled_id,
                                    "code": "ab_disabled",
                                    "name": "已停用外部业务库",
                                    "db_kind": DataSourceDbKind.POSTGRESQL.value,
                                    "host": biz_host,
                                    "port": biz_port,
                                    "database_name": ext_db_name,
                                    "schema_name": "public",
                                    "username": biz_user,
                                    "encrypted_password": enc_pwd_disabled,
                                    "password_last4": biz_pass[-4:] if biz_pass else "none",
                                    "ssl_mode": DataSourceSslMode.DISABLE.value,
                                    "allowed_tables": ["ab_quotes"],
                                    "status": DataSourceStatus.DISABLED.value,
                                    "created_by_employee_id": emp_a_id,
                                    "version": 1,
                                },
                            ]
                        )
                    )
                    conn.exec_driver_sql(
                        "INSERT INTO analysis_datasets (id, name, owner_employee_id, source_id, definition, version) "
                        "VALUES (%(id)s, %(name)s, %(owner)s, %(src)s, CAST(%(defn)s AS jsonb), 1)",
                        [
                            {
                                "id": ds_ab_id,
                                "name": "AB部门旧外表",
                                "owner": emp_a_id,
                                "src": src_ok_id,
                                "defn": json.dumps(
                                    {
                                        "schema_version": 1,
                                        "kind": "external",
                                        "external": {
                                            "source_id": str(src_ok_id),
                                            "table": "ab_quotes",
                                            "department_id_column": "dept_id",
                                            "employee_no_column": None,
                                            "person_related": False,
                                            "columns": {"brand": "dimension", "price": "measure"},
                                        },
                                    },
                                    ensure_ascii=False,
                                ),
                            },
                            {
                                "id": ds_ambiguous_id,
                                "name": "歧义停用旧外表",
                                "owner": emp_a_id,
                                "src": src_disabled_id,
                                "defn": json.dumps(
                                    {
                                        "schema_version": 1,
                                        "kind": "external",
                                        "external": {
                                            "source_id": str(src_disabled_id),
                                            "table": "ab_quotes",
                                            "department_id_column": "dept_id",
                                            "employee_no_column": None,
                                            "person_related": False,
                                            "columns": {"brand": "dimension", "price": "measure"},
                                        },
                                    },
                                    ensure_ascii=False,
                                ),
                            },
                        ],
                    )
                    conn.execute(
                        sa.insert(ObjectGrant).values(
                            [
                                {
                                    "id": uuid4(),
                                    "object_type": ObjectGrantObjectType.ANALYSIS_DATASET,
                                    "object_id": ds_ab_id,
                                    "grantee_type": ObjectGrantGranteeType.EMPLOYEE.value,
                                    "grantee_id": emp_a_id,
                                    "include_descendants": False,
                                    "access_level": ObjectGrantAccessLevel.READ.value,
                                    "granted_by_employee_id": emp_a_id,
                                },
                                {
                                    "id": uuid4(),
                                    "object_type": ObjectGrantObjectType.ANALYSIS_DATASET,
                                    "object_id": ds_ambiguous_id,
                                    "grantee_type": ObjectGrantGranteeType.DEPARTMENT.value,
                                    "grantee_id": deleted_dept,
                                    "include_descendants": False,
                                    "access_level": ObjectGrantAccessLevel.READ.value,
                                    "granted_by_employee_id": emp_a_id,
                                },
                            ]
                        )
                    )
            finally:
                pre_engine.dispose()

            _seed_pre_upgrade_rbac(
                tenant_sync_str,
                employee_id=emp_a_id,
                department_id=dept_a,
                permission_codes=[ANALYSIS_DATASET_READ, ORG_DEPARTMENT_READ],
            )

            # 4. 在升级前签发一枚短时分析凭据（绑定升级前权限修订号）
            plan_perms = frozenset({ANALYSIS_DATASET_READ, ORG_DEPARTMENT_READ})
            fixed_now = datetime.now(UTC)
            pre_async = create_async_engine(_to_async_url(tenant_url), poolclass=NullPool)
            try:
                sf_pre = async_sessionmaker(pre_async, expire_on_commit=False)
                async with sf_pre() as sess_pre:
                    grants_pre = await load_tenant_grants(
                        sess_pre,
                        tenant_id=tenant_id,
                        employee_id=emp_a_id,
                        plan_permissions=plan_perms,
                    )
                    pre_auth_rev = grants_pre.policy_version
                    ctx_pre = TenantContext(
                        tenant_id=tenant_id,
                        tenant_code="p110_drill",
                        tenant_name="迁移复演租户",
                        account_id=emp_a_account,
                        employee_id=emp_a_id,
                        session_id=None,
                        session_version=1,
                        plan_permissions=plan_perms,
                        request_id="req-p110-pre",
                        grants=grants_pre,
                    )
                    aad_pre = binding(ctx_pre, canvas_id, 1, {ds_ab_id: 1}, 5)
                    old_receipt = Receipt(
                        expires=fixed_now + timedelta(minutes=5),
                        facts=Facts(node="N1", suppressed=False, items=()),
                        groups=(),
                        aliases=(),
                    )
                    old_token = old_receipt.seal(box, aad_pre)
            finally:
                await pre_async.dispose()

            # 5. 通过真实 migrate_tenant 执行租户升级至 tenant head（含库身份标记核验、迁移链
            #    ade912340011..ade912340015、权限目录同步、policy_version 递增与 NOTIFY），绝不手动 bump。
            plat_async = create_async_engine(_to_async_url(plat_url), poolclass=NullPool)
            try:
                plat_sf = async_sessionmaker(plat_async, expire_on_commit=False)
                plan_id = uuid4()
                async with plat_sf() as p_sess:
                    p_sess.add(
                        PlatformAccount(
                            id=emp_a_account,
                            username=f"p110_admin_{suffix}",
                            display_name="迁移复演管理员",
                            email=f"p110_{suffix}@example.com",
                            password_hash="not-used-in-drill",
                            status=PlatformAccountStatus.ACTIVE,
                            password_change_required=False,
                        )
                    )
                    p_sess.add(
                        Plan(
                            id=plan_id,
                            code=f"plan_{suffix}",
                            name="迁移复演套餐",
                            status=PlanStatus.ENABLED,
                            max_users=100,
                            storage_quota_gb=10,
                            permission_codes=sorted(list_permission_codes(scope=PermissionScope.TENANT)),
                        )
                    )
                    await p_sess.flush()
                    p_sess.add(
                        Tenant(
                            id=tenant_id,
                            code=tenant_code,
                            name="迁移复演租户",
                            plan_id=plan_id,
                            lifecycle_status=TenantLifecycleStatus.READY,
                            migration_status=TenantMigrationStatus.COMPLETED,
                            schema_revision=_PRE_UPGRADE_REVISION,
                            database_name=tenant_db_name,
                            initial_admin_account_id=emp_a_account,
                            initiated_by_account_id=emp_a_account,
                            ready_at=fixed_now,
                        )
                    )
                    await p_sess.commit()

                with bind_config_store(ConfigStore.create_defaults_store(secret_box=box)):
                    mig_res = await migrate_tenant(
                        tenant_id,
                        platform_engine=plat_async,
                        migration_database_url=plat_sync_str,
                    )
                if mig_res.outcome is not TenantMigrationOutcome.SUCCEEDED:
                    raise RuntimeError(f"演练 migrate_tenant 升级失败：{mig_res.error_message}")
            finally:
                await plat_async.dispose()
            upgraded_rev = read_database_alembic_revision(admin_url_str, database_name=tenant_db_name) or ""
            post_check_async = create_async_engine(_to_async_url(tenant_url), poolclass=NullPool)
            try:
                sf_post = async_sessionmaker(post_check_async, expire_on_commit=False)
                async with sf_post() as sess_post:
                    grants_post = await load_tenant_grants(
                        sess_post,
                        tenant_id=tenant_id,
                        employee_id=emp_a_id,
                        plan_permissions=plan_perms,
                    )
                    ds_ab_post_ver = await sess_post.scalar(
                        sa.select(AnalysisDataset.version).where(AnalysisDataset.id == ds_ab_id)
                    )
                    ctx_post = TenantContext(
                        tenant_id=tenant_id,
                        tenant_code="p110_drill",
                        tenant_name="迁移复演租户",
                        account_id=emp_a_account,
                        employee_id=emp_a_id,
                        session_id=None,
                        session_version=1,
                        plan_permissions=plan_perms,
                        request_id="req-p110-post",
                        grants=grants_post,
                    )
                    aad_post = binding(ctx_post, canvas_id, 1, {ds_ab_id: int(ds_ab_post_ver or 1)}, 5)
                    old_cred_invalidated = False
                    try:
                        open_evidence(old_token, box, aad_post, lambda: fixed_now)
                    except AppError as exc:
                        old_cred_invalidated = exc.code is ErrorCode.VALIDATION_FAILED
            finally:
                await post_check_async.dispose()

            # 6. 核验升级后 A/B 部门防放宽与歧义外表阻断
            (
                up_rows,
                up_sum,
                up_base_ok,
                up_amb_blocked,
                up_amb_reason,
                inv_summary,
                post_auth_rev,
                ab_status,
                ab_mode,
                amb_status,
                up_regressions,
            ) = await _verify_tenant_db_ab_isolation(
                tenant_db_url=tenant_url,
                admin_url_str=admin_url_str,
                tenant_id=tenant_id,
                emp_a_id=emp_a_id,
                emp_a_account=emp_a_account,
                dept_a=dept_a,
                ds_ab_id=ds_ab_id,
                ds_ambiguous_id=ds_ambiguous_id,
                box=box,
                enc_key=enc_key,
                storage_root=dump_tmp_dir,
            )

            # 7. 单租户备份导出 + 清单 SHA-256 核验 + 恢复到全新数据库并再次验证防放宽红线
            dump_file = dump_tmp_dir / f"{tenant_db_name}.dump"
            manifest = dump_database(
                admin_url_str,
                database_name=tenant_db_name,
                output_path=dump_file,
                tenant_id=tenant_id,
                tenant_code="p110_drill",
                schema_revision=upgraded_rev,
            )
            verified_manifest = load_and_verify_dump_manifest(dump_file)
            if verified_manifest.sha256 != manifest.sha256:
                raise RuntimeError("单租户转储清单 SHA-256 核验不一致")

            try:
                restore_dump_into_new_database(
                    admin_url_str,
                    target_database_name=restored_db_name,
                    dump_path=dump_file,
                    identity_comment=tenant_marker,
                    recreate_if_exists=True,
                )
                restored_rev = read_database_alembic_revision(admin_url_str, database_name=restored_db_name) or ""
                restored_url = admin_url.set(database=restored_db_name)
                (
                    rst_rows,
                    rst_sum,
                    rst_base_ok,
                    rst_amb_blocked,
                    _,
                    _,
                    _,
                    _,
                    _,
                    _,
                    rst_regressions,
                ) = await _verify_tenant_db_ab_isolation(
                    tenant_db_url=restored_url,
                    admin_url_str=admin_url_str,
                    tenant_id=tenant_id,
                    emp_a_id=emp_a_id,
                    emp_a_account=emp_a_account,
                    dept_a=dept_a,
                    ds_ab_id=ds_ab_id,
                    ds_ambiguous_id=ds_ambiguous_id,
                    box=box,
                    enc_key=enc_key,
                    storage_root=dump_tmp_dir,
                )
            finally:
                _drop_pg_database(admin_url, restored_db_name)

            expected_head = get_migration_head(TENANT_ALEMBIC_SECTION, alembic_ini=DEFAULT_ALEMBIC_INI)
            all_regressions = list(up_regressions) + list(rst_regressions)
            if upgraded_rev != expected_head:
                all_regressions.append(f"upgraded_rev_mismatch:{upgraded_rev}!={expected_head}")
            if restored_rev != expected_head:
                all_regressions.append(f"restored_rev_mismatch:{restored_rev}!={expected_head}")
            if ab_status != DatasetScopeMigrationStatus.MIGRATED_EQUIVALENT.value:
                all_regressions.append(f"unexpected_normal_status:{ab_status}")
            if ab_mode != DatasetRowScopeMode.DEPARTMENT_DOMAIN.value:
                all_regressions.append(f"unexpected_normal_row_scope:{ab_mode}")
            if amb_status != DatasetScopeMigrationStatus.PENDING_MANUAL_REVIEW.value or not up_amb_blocked:
                all_regressions.append(f"ambiguous_not_blocked:{amb_status}")
            if not rst_amb_blocked:
                all_regressions.append("restored_ambiguous_not_blocked")
            if not old_cred_invalidated:
                all_regressions.append("old_credential_still_valid")

            passed = (
                not all_regressions
                and up_base_ok
                and rst_base_ok
                and up_amb_blocked
                and rst_amb_blocked
                and old_cred_invalidated
            )
            return MigrationAndRestoreDrillReport(
                passed=passed,
                upgraded_revision=upgraded_rev,
                restored_revision=restored_rev,
                normal_dataset_status=ab_status,
                normal_dataset_row_scope_mode=ab_mode,
                ambiguous_dataset_status=amb_status,
                ambiguous_dataset_blocked=up_amb_blocked,
                ambiguous_denied_reason=up_amb_reason,
                pre_upgrade_auth_revision=pre_auth_rev,
                post_upgrade_auth_revision=post_auth_rev,
                old_credential_invalidated=old_cred_invalidated,
                upgraded_a_dept_rows=up_rows,
                upgraded_a_dept_sum=up_sum,
                upgraded_baseline_passed=up_base_ok,
                restored_manifest_sha256=verified_manifest.sha256,
                restored_dump_size_bytes=verified_manifest.size_bytes,
                restored_a_dept_rows=rst_rows,
                restored_a_dept_sum=rst_sum,
                restored_baseline_passed=rst_base_ok,
                restored_ambiguous_blocked=rst_amb_blocked,
                inventory_summary=inv_summary,
                regressions=tuple(all_regressions),
            )
    finally:
        shutil.rmtree(dump_tmp_dir, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="第一阶段 P1-10（#317）千万行代表性市场分析容量基准与旧外表迁移/单租户恢复复演工具",
    )
    parser.add_argument(
        "--scales",
        nargs="+",
        default=["100000,1000000,10000000"],
        help="规模行数清单，支持逗号或空格分隔（如 --scales 100000,1000000,10000000）",
    )
    parser.add_argument(
        "--mode",
        choices=("all", "benchmark", "migration-drill"),
        default="all",
        help="执行模式：all（基准+迁移恢复复演）、benchmark（仅容量基准）、migration-drill（仅迁移与单租户恢复复演）",
    )
    parser.add_argument(
        "--admin-url",
        default=None,
        help="PG18 管理员连接串（缺省读取 TEST_POSTGRES_ADMIN_URL 或 MIGRATION_DATABASE_URL；严禁打印）",
    )
    parser.add_argument("--seed", type=int, default=GOLDEN_SEED, help="合成样本固定随机种子")
    parser.add_argument("--duplicate-rate", type=float, default=0.2, help="重复采集行比例（默认 0.2）")
    parser.add_argument("--store-count", type=int, default=1000, help="唯一门店维表规模（默认 1000）")
    parser.add_argument("--concurrency", type=int, default=2, help="并发子进程探测数量（默认 2）")
    parser.add_argument(
        "--duckdb-memory-limit-mb",
        type=int,
        default=256,
        help="DuckDB 溢出观测路径内存上限 MB（默认 256）",
    )
    parser.add_argument("--skip-pg-benchmark", action="store_true", help="跳过真实 PG18 外部表基准路径")
    parser.add_argument("--skip-cancellation", action="store_true", help="跳过独立子进程中途取消探针")
    parser.add_argument("--output-json", type=Path, default=None, help="可选：将结构化复演报告同时写入指定 JSON 文件")

    args = parser.parse_args(argv)
    raw_admin = (
        args.admin_url or os.environ.get("TEST_POSTGRES_ADMIN_URL") or os.environ.get("MIGRATION_DATABASE_URL") or ""
    )
    admin_url = make_url(raw_admin) if raw_admin.strip() else None

    if args.mode in ("all", "migration-drill") and admin_url is None:
        print(
            json.dumps(
                {"error": "缺少 PG18 管理连接串，请通过 --admin-url 或 TEST_POSTGRES_ADMIN_URL 提供"},
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 2

    report: dict[str, Any] = {
        "drill": "p1_10_acceptance_drill",
        "mode": args.mode,
        "executed_at": datetime.now(UTC).isoformat(),
    }
    overall_passed = True

    if args.mode in ("all", "benchmark"):
        scales = _parse_scales(args.scales)
        bench_result = _run_scale_benchmarks(
            scales=scales,
            seed=args.seed,
            duplicate_rate=args.duplicate_rate,
            store_count=args.store_count,
            concurrency=args.concurrency,
            duckdb_memory_limit_mb=args.duckdb_memory_limit_mb,
            admin_url=admin_url,
            skip_pg_benchmark=args.skip_pg_benchmark,
            skip_cancellation=args.skip_cancellation,
        )
        report["benchmark"] = bench_result
        overall_passed = overall_passed and bool(bench_result["passed"])

    if args.mode in ("all", "migration-drill"):
        assert admin_url is not None
        drill_res = asyncio.run(_run_migration_and_restore_drill(admin_url))
        report["migration_and_restore_drill"] = asdict(drill_res)
        overall_passed = overall_passed and drill_res.passed

    report["overall_passed"] = overall_passed
    rendered = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output_json is not None:
        args.output_json.parent.mkdir(parents=True, exist_ok=True)
        args.output_json.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0 if overall_passed else 1


if __name__ == "__main__":
    sys.exit(main())
