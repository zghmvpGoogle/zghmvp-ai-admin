"""Q3-03（#388）外部只读 PostgreSQL 18 分批提取 + 真实隔离外存画布容量验收集成测试。"""

from __future__ import annotations

import os
from pathlib import Path
from uuid import uuid4

import polars as pl
import psycopg
import pytest
from psycopg import sql as pg_sql
from sqlalchemy.engine import make_url

from app.core.config_registry import (
    ANALYSIS_MEMORY_MB_KEY,
    ANALYSIS_SOURCE_MAX_ROWS_KEY,
    ANALYSIS_SPILL_MAX_MB_KEY,
    ANALYSIS_THREADS_KEY,
    ANALYSIS_TIMEOUT_SECONDS_KEY,
)
from app.engine.analytics.readonly_pg import PgTableExtractSpec, extract_table_adaptive_from_readonly_pg
from app.modules.data_sources.connector import BusinessPgTarget, open_verified_readonly_pg_connection
from scripts.q3_03_capacity_acceptance_drill import (
    DEFAULT_SEED,
    run_full_app_service_probe,
    run_scale_benchmark,
)


def test_adaptive_readonly_pg_extract_does_not_truncate_when_spill_threshold_below_batch_rows(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """回归：只读 PG 自适应提取首次越阈上调 fetch_size 至 batch_rows 时不得按新值误判结束而提前截断。"""
    total_rows = 15_000
    suffix = uuid4().hex[:8]
    db_name = f"ext_q303_adp_{suffix}"
    ro_user = f"q303_adp_ro_{suffix}"
    ro_pass = f"ro_{uuid4().hex}"
    parsed = make_url(platform_admin_url)
    admin_dsn = parsed.render_as_string(hide_password=False).replace("postgresql+psycopg://", "postgresql://", 1)
    ext_dsn = (
        parsed.set(database=db_name)
        .render_as_string(hide_password=False)
        .replace("postgresql+psycopg://", "postgresql://", 1)
    )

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

    try:
        with psycopg.connect(ext_dsn, autocommit=True) as conn, conn.cursor() as cur:
            cur.execute("CREATE TABLE adp_items (row_id BIGINT NOT NULL, grp TEXT NOT NULL)")
            cur.execute(
                pg_sql.SQL(
                    "INSERT INTO adp_items (row_id, grp) "
                    "SELECT i, 'G' || MOD(i, 5)::TEXT FROM generate_series(0::BIGINT, {last_i}::BIGINT) AS t(i)"
                ).format(last_i=pg_sql.Literal(total_rows - 1))
            )
            cur.execute(
                pg_sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                    pg_sql.Identifier(db_name), pg_sql.Identifier(ro_user)
                )
            )
            cur.execute(pg_sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(pg_sql.Identifier(ro_user)))
            cur.execute(pg_sql.SQL("GRANT SELECT ON TABLE public.adp_items TO {}").format(pg_sql.Identifier(ro_user)))

        target = BusinessPgTarget(
            host=parsed.host or "127.0.0.1",
            port=int(parsed.port or 5432),
            database_name=db_name,
            schema_name="public",
            username=ro_user,
            password=ro_pass,
            ssl_mode="disable",
        )
        spec = PgTableExtractSpec(table_name="adp_items", columns=["row_id", "grp"])

        # 场景 1 & 2：spill_threshold_rows 严格小于 batch_rows=4096（首批即越阈与跨批越阈均不得提前截断）
        for idx, threshold in enumerate((0, 1500)):
            out_dir = tmp_path / f"spill_{idx}"

            def _mk_dir(d: Path = out_dir) -> Path:
                d.mkdir(mode=0o700, parents=True, exist_ok=True)
                return d

            with open_verified_readonly_pg_connection(
                target,
                platform_database_name="postgres_sentinel_unused",
                statement_timeout_ms=30_000,
                max_statement_timeout_ms=60_000,
            ) as (pg_conn, _ver):
                adaptive = extract_table_adaptive_from_readonly_pg(
                    pg_conn,
                    schema_name="public",
                    allowed_tables=["adp_items"],
                    spec=spec,
                    spill_threshold_rows=threshold,
                    output_dir_factory=_mk_dir,
                    max_rows=50_000,
                    batch_rows=4096,
                    max_bytes=64 * 1024 * 1024,
                )
            assert adaptive.frame is None
            assert adaptive.streamed is not None
            assert adaptive.row_count == total_rows
            assert adaptive.streamed.row_count == total_rows
            assert adaptive.streamed.batch_count >= 4
            merged = pl.concat([pl.read_parquet(p) for p in adaptive.streamed.parquet_paths], how="vertical")
            assert merged.height == total_rows
            assert merged["row_id"].n_unique() == total_rows
            assert merged["row_id"].min() == 0
            assert merged["row_id"].max() == total_rows - 1

        # 场景 3：不越阈（spill_threshold_rows=20_000）时零落盘且完整返回内存 DataFrame
        factory_called = False

        def _should_not_spill() -> Path:
            nonlocal factory_called
            factory_called = True
            return tmp_path / "unexpected_spill"

        with open_verified_readonly_pg_connection(
            target,
            platform_database_name="postgres_sentinel_unused",
            statement_timeout_ms=30_000,
            max_statement_timeout_ms=60_000,
        ) as (pg_conn, _ver):
            in_mem = extract_table_adaptive_from_readonly_pg(
                pg_conn,
                schema_name="public",
                allowed_tables=["adp_items"],
                spec=spec,
                spill_threshold_rows=20_000,
                output_dir_factory=_should_not_spill,
                max_rows=50_000,
                batch_rows=4096,
            )
        assert factory_called is False
        assert in_mem.streamed is None
        assert in_mem.frame is not None
        assert in_mem.row_count == total_rows
        assert in_mem.frame.height == total_rows
        assert in_mem.frame["row_id"].n_unique() == total_rows
    finally:
        with psycopg.connect(admin_dsn, autocommit=True) as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
                (db_name,),
            )
            cur.execute(pg_sql.SQL("DROP DATABASE IF EXISTS {}").format(pg_sql.Identifier(db_name)))
            cur.execute(pg_sql.SQL("DROP ROLE IF EXISTS {}").format(pg_sql.Identifier(ro_user)))


def test_real_pg18_batched_extract_and_isolated_ooc_canvas_100k_matches_fraction_truth(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """外部只读 PG18（100,000 行）走服务端游标分批提取 -> 严格销毁原始分片 -> 真实 plan_ooc 画布执行与真值核对。"""
    result = run_scale_benchmark(
        scale_rows=100_000,
        source_kind="pg",
        work_root=tmp_path,
        pg_admin_url=platform_admin_url,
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
    assert result.prepare_seconds > 0.0
    assert result.execute_seconds > 0.0
    assert result.raw_stage_cleaned is True
    assert result.workspace_cleaned is True
    assert result.worker_pids
    for pid in result.worker_pids:
        with pytest.raises(ProcessLookupError):
            os.killpg(pid, 0)


def test_full_app_service_entry_100k_out_of_core_canvas_matches_fraction_truth(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """Layer A 真实应用全链路入口（HTTP execute->service->validation->RunTracker->Job->plan_ooc）10 万行验收。"""
    result = run_full_app_service_probe(
        scale_rows=100_000,
        pg_admin_url=platform_admin_url,
        work_root=tmp_path / "full_app",
        memory_mb=256,
        spill_max_mb=512,
        timeout_seconds=60.0,
        threads=2,
        seed=DEFAULT_SEED,
    )
    assert result.passed is True
    assert result.http_status == 200
    assert result.worker_kind == "plan_ooc"
    assert result.truth_verified is True
    assert result.hidden_column_stripped is True
    assert result.restricted_detail_rows_empty is True
    assert result.dedup_row_count == 80_000
    assert result.prepare_seconds > 0.0
    assert result.execute_seconds > 0.0
    assert result.http_total_seconds >= result.execute_seconds
    assert result.workspace_cleaned is True
    assert result.all_workers_reaped is True
    assert result.active_runs_remaining == 0
    assert result.effective_config[ANALYSIS_SOURCE_MAX_ROWS_KEY] == 100_000
    assert result.effective_config[ANALYSIS_TIMEOUT_SECONDS_KEY] == 60
    assert result.effective_config[ANALYSIS_SPILL_MAX_MB_KEY] == 512
    assert result.effective_config[ANALYSIS_MEMORY_MB_KEY] == 256
    assert result.effective_config[ANALYSIS_THREADS_KEY] == 2
    assert result.worker_pids
    for pid in result.worker_pids:
        with pytest.raises(ProcessLookupError):
            os.killpg(pid, 0)
