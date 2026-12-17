"""第六批实库 PG18 端到端集成回归测试（BL-037 / BL-038 / BL-012 / BL-034）。

覆盖范围：
1. BL-037（外部只读 PG18 流式 COPY 边界与取消）：
   - 单列全 NULL（文本/整数）不丢空行、前导 NULL、空串 `""` 与 `NULL`、字面量 `"NA"/"null"/"\\N"/"00123"`；
   - 中文、双引号、内嵌换行与逗号、多批次 `NUMERIC(18, 4)`；
   - 非 ISO `DateStyle='German, DMY'` 与 `TimeZone='Asia/Shanghai'` 下 `DATE`/`TIMESTAMP`/`TIMESTAMPTZ` 无静默改值；
   - 非 UTF8 `client_encoding='LATIN1'` 立即 Fail-Fast 拒绝；
   - COPY 进行中取消快速中止。
2. BL-038（节点缓存删画布、五类回滚安全、先验后记命中与容量配额 LRU/TTL）：
   - 含多归属者缓存的画布删除：DB 行清零、托管文件退配额并在提交后物理删除；
   - 删画布回滚 / 覆盖写回滚 / 同事务多节点失败回滚 / SAVEPOINT 回滚 / 容量淘汰回滚：
     旧文件绝不误删、已回滚新文件立即清理零残留；
   - `record_hit=False` 未采纳不虚增 `hit_count`，采纳后 `record_node_cache_hits` 精确递增；
   - `analysis.cache_max_mb` 配置项生效、TTL 优先 + LRU 淘汰与单条超限优雅跳过。
3. BL-012（节点目录 API 外存标记与外存执行跳过缓存写）：
   - `GET /api/v1/tenant/analysis/node-types` 对全部 19 个外存算子返回 `out_of_core_supported=True`，
     其余算子（`excel`/`sql`/`python`/`subflow`/`lookup`/`org_match`/`window_stats`/`ml_*`）返回 `False`。
4. BL-034（纯 PG18 跨实例公平并发调度、心跳失租/锁挂起超时、连接池安全、跨实例外链限流与有序留存）：
   - 缺平台引擎立即 Fail-Fast，无进程内双轨；
   - 双实例共享全局上限、单租户上限、低负载防饿死与跨实例 `snapshot()`；
   - 过期租约严禁复活并立即触发 `on_lease_lost` + 由另一实例回收；
   - 第二连接持行锁模拟续租挂起跨过租约截止时间：`asyncio.timeout + clock_timestamp()` 准时触发失租回调；
   - `RunTracker` 失租回调立即取消活跃隔离 `Job` 与 `checkpoint()`；
   - 极小连接池（`pool_size=2, max_overflow=0`）并发不死锁；
   - 双实例共享 PG18 公开外链滑窗限流（含 404 探针、60/min 满额返回 429 + Retry-After）；
   - `max_views` 耗尽外链自动释放套餐外链配额；
   - 二阶段有序外链+访问日志清理与 `run_tenant_retention_sweep` / 平台过期运行态清理（零 RESTRICT 冲突）。
"""

from __future__ import annotations

import asyncio
import hashlib
import secrets
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import cast
from unittest.mock import Mock, patch
from uuid import UUID, uuid4

import polars as pl
import psycopg
import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from psycopg import sql as pg_sql
from pydantic import SecretStr
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from app.auth import TenantContext
from app.auth.authorization import TenantGrants
from app.auth.permission_engine import (
    AuthorizationInput,
    DataScopeType,
    DepartmentClosure,
    RoleAssignment,
    RoleDefinition,
    evaluate_effective_grants,
)
from app.auth.permissions import (
    ANALYSIS_CANVAS_EXECUTE,
    ANALYSIS_CANVAS_MANAGE,
    ANALYSIS_CANVAS_READ,
)
from app.core.config_registry import (
    ANALYSIS_CACHE_MAX_MB_KEY,
    StricterDirection,
    get_config_declaration,
)
from app.core.config_store import ConfigStore, bind_config_store
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import SecretBox, generate_encryption_key
from app.core.settings import AppEnv, Settings
from app.db.platform.accounts import PlatformAccount, PlatformAccountStatus
from app.db.platform.analysis_runtime import AnalysisFairnessSlot, PublicShareRateLimitHit
from app.db.platform.plans import Plan as BillingPlan
from app.db.platform.plans import PlanStatus
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.platform.tenants import Tenant, TenantLifecycleStatus, TenantMigrationStatus
from app.db.tenant.analysis import (
    AnalysisCanvas,
    AnalysisNodeCache,
    AnalysisShareAccessOutcome,
    AnalysisShareLink,
    AnalysisShareLinkAccessLog,
    AnalysisShareTargetKind,
)
from app.db.tenant.departments import Department
from app.db.tenant.employees import Employee, EmployeeType
from app.db.tenant.files import FileStatus, StoredFile, TenantStorageUsage
from app.engine.analytics.isolation import Cancelled, Job
from app.engine.analytics.readonly_pg import (
    DuckDBSourceError,
    PgTableExtractSpec,
    extract_table_adaptive_from_readonly_pg,
    extract_table_to_parquet_from_readonly_pg,
)
from app.engine.analytics.registry import OOC_SUPPORTED_TYPE_NAMES
from app.engine.analytics.sandbox import Limits
from app.main import create_app
from app.modules.analysis import cache_service
from app.modules.analysis.quotas_service import (
    TenantFairnessScheduler,
    cleanup_stale_fairness_slots,
    enforce_analysis_share_link_quota,
)
from app.modules.analysis.runs import RunTracker
from app.modules.analysis.shares_service import (
    _check_public_share_rate_limit,
    cleanup_expired_share_links_and_logs,
    cleanup_stale_public_share_rate_limit_hits,
)
from app.modules.audit.retention import run_tenant_retention_sweep
from app.modules.data_sources.connector import BusinessPgTarget, open_verified_readonly_pg_connection
from app.tenancy import dispose_all_tenant_engines
from app.tenancy.naming import build_tenant_database_url
from tests.conftest import TEST_STORAGE_ROOT, temporary_platform_database, temporary_tenant_database
from tests.fixtures.permission_matrix_sample import (
    GOLDEN_ACCOUNT_PASSWORD,
    build_golden_sample,
    cleanup_golden_sample,
)


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "X-Requested-With": "XMLHttpRequest"}


def _seed_tenant_and_ctx(
    platform_db_url: str,
    tenant_db_url: str,
    *,
    tenant_code: str = "t_batch6",
) -> tuple[UUID, TenantContext, TenantContext, UUID]:
    """在临时平台库与租户库创建 1 个租户、2 名员工与 1 张画布。"""
    tenant_id = uuid4()
    acc1_id, acc2_id = uuid4(), uuid4()
    emp1_id, emp2_id = uuid4(), uuid4()
    dept_id = uuid4()
    canvas_id = uuid4()
    plan_id = uuid4()

    async def _seed() -> None:
        p_engine = create_platform_engine(platform_db_url)
        t_engine = create_async_engine(tenant_db_url)
        try:
            async with async_sessionmaker(t_engine, expire_on_commit=False)() as ts:
                alembic_rev = (
                    await ts.execute(sa.text("SELECT version_num FROM alembic_version LIMIT 1"))
                ).scalar_one()
            async with (
                async_sessionmaker(p_engine, expire_on_commit=False)() as ps,
                ps.begin(),
            ):
                for aid, suffix in ((acc1_id, "u1"), (acc2_id, "u2")):
                    ps.add(
                        PlatformAccount(
                            id=aid,
                            username=f"{tenant_code}_{suffix}_{aid.hex[:6]}",
                            display_name=f"员工_{suffix}",
                            email=f"{suffix}_{aid.hex[:6]}@example.com",
                            password_hash="not-used-in-direct-service-test",
                            status=PlatformAccountStatus.ACTIVE,
                        )
                    )
                ps.add(
                    BillingPlan(
                        id=plan_id,
                        code=f"plan_{tenant_id.hex[:8]}",
                        name="第六批测试套餐",
                        status=PlanStatus.ENABLED,
                        permission_codes=sorted(
                            {ANALYSIS_CANVAS_READ, ANALYSIS_CANVAS_EXECUTE, ANALYSIS_CANVAS_MANAGE}
                        ),
                        storage_quota_gb=10,
                        max_analysis_share_links=1,
                    )
                )
                await ps.flush()
                ps.add(
                    Tenant(
                        id=tenant_id,
                        code=tenant_code,
                        name="第六批测试租户",
                        plan_id=plan_id,
                        database_name=f"tenant_{tenant_code}",
                        schema_revision=str(alembic_rev),
                        lifecycle_status=TenantLifecycleStatus.READY,
                        migration_status=TenantMigrationStatus.COMPLETED,
                        initiated_by_account_id=acc1_id,
                    )
                )
            async with async_sessionmaker(t_engine, expire_on_commit=False)() as ts, ts.begin():
                ts.add(Department(id=dept_id, name="分析部", sort_order=0))
                await ts.flush()
                ts.add(
                    Employee(
                        id=emp1_id,
                        account_id=acc1_id,
                        employee_no="E001",
                        display_name="员工甲",
                        primary_department_id=dept_id,
                        employee_type=EmployeeType.MEMBER.value,
                    )
                )
                ts.add(
                    Employee(
                        id=emp2_id,
                        account_id=acc2_id,
                        employee_no="E002",
                        display_name="员工乙",
                        primary_department_id=dept_id,
                        employee_type=EmployeeType.MEMBER.value,
                    )
                )
                await ts.flush()
                ts.add(
                    AnalysisCanvas(
                        id=canvas_id,
                        name="缓存测试画布",
                        created_by=emp1_id,
                        project_id=None,
                        definition={"schema_version": 2, "nodes": [], "edges": []},
                        is_recipe=False,
                        parameters=[],
                        confirmations={},
                        python_provenance={},
                        version=1,
                    )
                )
        finally:
            await t_engine.dispose()
            await p_engine.dispose()

    asyncio.run(_seed())

    all_perms = frozenset({ANALYSIS_CANVAS_READ, ANALYSIS_CANVAS_EXECUTE, ANALYSIS_CANVAS_MANAGE})

    def _build_ctx(account_id: UUID, employee_id: UUID) -> TenantContext:
        role = RoleDefinition(
            role_id="r_analyst",
            code="analyst",
            permission_codes=all_perms,
            data_scope_type=DataScopeType.ALL,
        )
        raw_grants = evaluate_effective_grants(
            AuthorizationInput(
                employee_id=employee_id,
                departments=DepartmentClosure.from_pairs((dept_id,), ((dept_id, dept_id),)),
                roles=(role,),
                assignments=(RoleAssignment(employee_id=employee_id, role_id="r_analyst", department_id=dept_id),),
                deny_rules=(),
                plan_permissions=all_perms,
            )
        )
        return TenantContext(
            tenant_id=tenant_id,
            tenant_code=tenant_code,
            tenant_name="第六批测试租户",
            account_id=account_id,
            employee_id=employee_id,
            session_id=uuid4(),
            session_version=1,
            plan_permissions=all_perms,
            request_id=f"req-batch6-{employee_id.hex[:6]}",
            grants=TenantGrants(raw=raw_grants, plan_permissions=all_perms, policy_version=1),
        )

    return tenant_id, _build_ctx(acc1_id, emp1_id), _build_ctx(acc2_id, emp2_id), canvas_id


# ──────────────────────────────────────────────────────────────────────────────
# BL-037: 外部只读 PG18 流式 COPY 极端边界、DateStyle/编码校验与取消回归
# ──────────────────────────────────────────────────────────────────────────────


def test_bl037_readonly_pg_copy_edge_cases_datestyle_encoding_and_cancel(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """实库 PG18 验证流式 COPY 的全 NULL、空串/字面量、中文换行引号、German DMY/上海时区、非 UTF8 拒绝与取消。"""
    suffix = uuid4().hex[:8]
    db_name = f"ext_bl037_{suffix}"
    ro_user = f"bl037_ro_{suffix}"
    ro_dmy_user = f"bl037_dmy_{suffix}"
    ro_latin_user = f"bl037_lat_{suffix}"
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
        for role in (ro_user, ro_dmy_user, ro_latin_user):
            cur.execute(
                pg_sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(pg_sql.Identifier(role), pg_sql.Literal(ro_pass))
            )
            cur.execute(
                pg_sql.SQL("ALTER ROLE {} SET default_transaction_read_only = on").format(pg_sql.Identifier(role))
            )
        cur.execute(pg_sql.SQL("ALTER ROLE {} SET DateStyle = 'German, DMY'").format(pg_sql.Identifier(ro_dmy_user)))
        cur.execute(pg_sql.SQL("ALTER ROLE {} SET TimeZone = 'Asia/Shanghai'").format(pg_sql.Identifier(ro_dmy_user)))
        cur.execute(pg_sql.SQL("ALTER ROLE {} SET client_encoding = 'LATIN1'").format(pg_sql.Identifier(ro_latin_user)))

    try:
        with psycopg.connect(ext_dsn, autocommit=True) as conn, conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE edge_cases (
                    id BIGINT NOT NULL,
                    txt TEXT,
                    amt NUMERIC(18, 4),
                    d DATE,
                    ts TIMESTAMP WITHOUT TIME ZONE,
                    tstz TIMESTAMPTZ
                );
                CREATE TABLE all_null_txt (v TEXT);
                CREATE TABLE all_null_int (v BIGINT);
                CREATE TABLE big_cancel (id BIGINT NOT NULL, payload TEXT NOT NULL);
                """
            )
            cur.execute(
                """
                INSERT INTO edge_cases (id, txt, amt, d, ts, tstz) VALUES
                    (1, NULL, NULL, NULL, NULL, NULL),
                    (
                        2, '', 0.0000, DATE '2025-03-15',
                        TIMESTAMP '2025-03-15 08:30:45.123456', TIMESTAMPTZ '2025-03-15 08:30:45+08'
                    ),
                    (
                        3, 'NA', 12345.6789, DATE '2024-02-29',
                        TIMESTAMP '2024-02-29 23:59:59', TIMESTAMPTZ '2024-02-29 23:59:59+08'
                    ),
                    (
                        4, 'null', -99.5000, DATE '2025-12-01',
                        TIMESTAMP '2025-12-01 00:00:00', TIMESTAMPTZ '2025-12-01 00:00:00+08'
                    ),
                    (
                        5, E'\\\\N', 0.0001, DATE '2025-01-01',
                        TIMESTAMP '2025-01-01 12:00:00', TIMESTAMPTZ '2025-01-01 12:00:00+00'
                    ),
                    (
                        6, '00123', 42.1000, DATE '2025-06-30',
                        TIMESTAMP '2025-06-30 18:15:00', TIMESTAMPTZ '2025-06-30 18:15:00+08'
                    ),
                    (
                        7, E'中文"引号",带逗号\\n二行\\r\\n三行', 999999.9999, DATE '2025-07-04',
                        TIMESTAMP '2025-07-04 09:00:00', TIMESTAMPTZ '2025-07-04 09:00:00+08'
                    );
                INSERT INTO all_null_txt (v) VALUES (NULL), (NULL), (NULL);
                INSERT INTO all_null_int (v) VALUES (NULL), (NULL), (NULL);
                INSERT INTO big_cancel (id, payload)
                SELECT i, repeat('x', 80) FROM generate_series(1, 50000) AS t(i);
                """
            )
            for role in (ro_user, ro_dmy_user, ro_latin_user):
                cur.execute(
                    pg_sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                        pg_sql.Identifier(db_name), pg_sql.Identifier(role)
                    )
                )
                cur.execute(pg_sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(pg_sql.Identifier(role)))
                cur.execute(
                    pg_sql.SQL("GRANT SELECT ON ALL TABLES IN SCHEMA public TO {}").format(pg_sql.Identifier(role))
                )

        def _target(username: str) -> BusinessPgTarget:
            return BusinessPgTarget(
                host=parsed.host or "127.0.0.1",
                port=int(parsed.port or 5432),
                database_name=db_name,
                schema_name="public",
                username=username,
                password=ro_pass,
                ssl_mode="disable",
            )

        # 1. German, DMY + Asia/Shanghai 角色跨多批次（batch_rows=2）提取 edge_cases，结果必须零失真
        out_edge = tmp_path / "edge_dmy"
        out_edge.mkdir(mode=0o700, parents=True)
        with open_verified_readonly_pg_connection(
            _target(ro_dmy_user),
            platform_database_name="postgres_sentinel_unused",
            statement_timeout_ms=30_000,
            max_statement_timeout_ms=60_000,
        ) as (pg_conn, _ver):
            streamed = extract_table_to_parquet_from_readonly_pg(
                pg_conn,
                schema_name="public",
                allowed_tables=["edge_cases", "all_null_txt", "all_null_int"],
                spec=PgTableExtractSpec(table_name="edge_cases", columns=["id", "txt", "amt", "d", "ts", "tstz"]),
                output_dir=out_edge,
                max_rows=100,
                batch_rows=2,
                max_bytes=16 * 1024 * 1024,
            )
            # 2. 单列全 NULL 文本与整数：3 行 NULL 必须完整保留，严禁 COPY CSV 跳过空行
            null_txt = extract_table_adaptive_from_readonly_pg(
                pg_conn,
                schema_name="public",
                allowed_tables=["all_null_txt"],
                spec=PgTableExtractSpec(table_name="all_null_txt", columns=["v"]),
                spill_threshold_rows=100,
                output_dir_factory=lambda: tmp_path / "unused_null_txt",
                max_rows=100,
                batch_rows=2,
                max_bytes=16 * 1024 * 1024,
            )
            null_int = extract_table_adaptive_from_readonly_pg(
                pg_conn,
                schema_name="public",
                allowed_tables=["all_null_int"],
                spec=PgTableExtractSpec(table_name="all_null_int", columns=["v"]),
                spill_threshold_rows=100,
                output_dir_factory=lambda: tmp_path / "unused_null_int",
                max_rows=100,
                batch_rows=2,
                max_bytes=16 * 1024 * 1024,
            )

        assert streamed.row_count == 7
        assert streamed.batch_count == 4
        df = pl.concat([pl.read_parquet(p) for p in streamed.parquet_paths], how="vertical").sort("id")
        assert df["txt"].to_list() == [
            None,
            "",
            "NA",
            "null",
            "\\N",
            "00123",
            '中文"引号",带逗号\n二行\r\n三行',
        ]
        assert df["amt"][0] is None
        assert df["amt"][1:].to_list() == pytest.approx(
            [0.0, 12345.6789, -99.5, 0.0001, 42.1, 999999.9999],
            rel=1e-9,
        )
        assert df["d"].to_list() == [
            None,
            date(2025, 3, 15),
            date(2024, 2, 29),
            date(2025, 12, 1),
            date(2025, 1, 1),
            date(2025, 6, 30),
            date(2025, 7, 4),
        ]
        assert df["ts"][1] == datetime(2025, 3, 15, 8, 30, 45, 123456)
        # Asia/Shanghai 08:30:45+08 统一转为 UTC 00:30:45+00:00
        assert df["tstz"][1] == datetime(2025, 3, 15, 0, 30, 45, tzinfo=UTC)
        assert df["tstz"][4] == datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC)

        assert null_txt.frame is not None
        assert null_txt.frame["v"].to_list() == [None, None, None]
        assert null_int.frame is not None
        assert null_int.frame["v"].to_list() == [None, None, None]

        # 3. 非 UTF8 client_encoding（LATIN1）必须 Fail-Fast 拒绝
        with (
            open_verified_readonly_pg_connection(
                _target(ro_latin_user),
                platform_database_name="postgres_sentinel_unused",
                statement_timeout_ms=30_000,
                max_statement_timeout_ms=60_000,
            ) as (latin_conn, _ver),
            pytest.raises(DuckDBSourceError, match="UTF8"),
        ):
            extract_table_adaptive_from_readonly_pg(
                latin_conn,
                schema_name="public",
                allowed_tables=["edge_cases"],
                spec=PgTableExtractSpec(table_name="edge_cases", columns=["id", "txt"]),
                spill_threshold_rows=100,
                output_dir_factory=lambda: tmp_path / "unused_latin",
                max_rows=100,
                batch_rows=10,
                max_bytes=16 * 1024 * 1024,
            )

        # 4. COPY 进行中触发取消必须抛出 Cancelled 且安全取消服务端查询
        checks = 0

        def _cancel_midstream() -> None:
            nonlocal checks
            checks += 1
            if checks >= 3:
                raise Cancelled("测试中途取消")

        out_cancel = tmp_path / "cancel_dir"
        out_cancel.mkdir(mode=0o700, parents=True)
        with open_verified_readonly_pg_connection(
            _target(ro_user),
            platform_database_name="postgres_sentinel_unused",
            statement_timeout_ms=30_000,
            max_statement_timeout_ms=60_000,
        ) as (cancel_conn, _ver):
            with pytest.raises(Cancelled):
                extract_table_to_parquet_from_readonly_pg(
                    cancel_conn,
                    schema_name="public",
                    allowed_tables=["big_cancel"],
                    spec=PgTableExtractSpec(table_name="big_cancel", columns=["id", "payload"]),
                    output_dir=out_cancel,
                    max_rows=50_000,
                    batch_rows=4096,
                    max_bytes=64 * 1024 * 1024,
                    check_cancelled=_cancel_midstream,
                )
            # 确认 cancel_safe 后连接仍可干净关闭
            assert checks >= 3
    finally:
        with psycopg.connect(admin_dsn, autocommit=True) as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
                (db_name,),
            )
            cur.execute(pg_sql.SQL("DROP DATABASE IF EXISTS {}").format(pg_sql.Identifier(db_name)))
            for role in (ro_user, ro_dmy_user, ro_latin_user):
                cur.execute(pg_sql.SQL("DROP ROLE IF EXISTS {}").format(pg_sql.Identifier(role)))


# ──────────────────────────────────────────────────────────────────────────────
# BL-038: 节点缓存删画布、五类回滚安全、先验后记命中与容量配额 LRU/TTL 回归
# ──────────────────────────────────────────────────────────────────────────────


def test_bl038_node_cache_delete_rollback_hit_count_and_capacity_eviction(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """实库 PG18 验证节点缓存删画布回收、五类事务/保存点回滚、先验后记命中及容量配额 TTL+LRU 淘汰。"""
    decl = get_config_declaration(ANALYSIS_CACHE_MAX_MB_KEY)
    assert decl.default == 256
    assert decl.minimum == 1
    assert decl.maximum == 16384
    assert decl.stricter_direction is StricterDirection.LOWER

    storage_root = tmp_path / "storage"
    storage_root.mkdir(mode=0o700, parents=True)

    with (
        temporary_platform_database(platform_admin_url) as (_p_db, platform_db_url),
        temporary_tenant_database(platform_admin_url) as (_t_db, tenant_db_url),
    ):
        tenant_id, ctx1, ctx2, canvas_id = _seed_tenant_and_ctx(platform_db_url, tenant_db_url)
        ds_id = str(uuid4())
        scope_sig = "a" * 64
        plan_sha = "b" * 64
        base_now = datetime(2026, 12, 17, 10, 0, tzinfo=UTC)
        df_small = pl.DataFrame({"k": [f"item-{i}" for i in range(40)], "v": list(range(40))})

        def _disk_files() -> set[Path]:
            return {p for p in storage_root.rglob("*") if p.is_file()}

        async def _verify() -> None:
            p_engine = create_platform_engine(platform_db_url)
            t_engine = create_async_engine(tenant_db_url)
            p_factory = async_sessionmaker(p_engine, expire_on_commit=False)
            t_factory = async_sessionmaker(t_engine, expire_on_commit=False)
            try:
                # 1. 写入两条分属不同员工的缓存并提交
                async with p_factory() as ps, t_factory() as ts:
                    async with ts.begin():
                        e1 = await cache_service.store_node_cache(
                            ctx1,
                            ts,
                            ps,
                            canvas_id=canvas_id,
                            node_id="n1",
                            scope_signature_sha256=scope_sig,
                            upstream_plan_sha256=plan_sha,
                            dataset_versions={ds_id: 1},
                            storage_root=storage_root,
                            frame=df_small,
                            clock=lambda: base_now,
                        )
                        e2 = await cache_service.store_node_cache(
                            ctx2,
                            ts,
                            ps,
                            canvas_id=canvas_id,
                            node_id="n2",
                            scope_signature_sha256=scope_sig,
                            upstream_plan_sha256=plan_sha,
                            dataset_versions={ds_id: 1},
                            storage_root=storage_root,
                            frame=df_small,
                            clock=lambda: base_now,
                        )
                    f1 = await ts.get(StoredFile, e1.stored_file_id)
                    f2 = await ts.get(StoredFile, e2.stored_file_id)
                    assert f1 is not None
                    assert f2 is not None
                    p1 = storage_root / f1.storage_key
                    p2 = storage_root / f2.storage_key
                    assert p1.exists()
                    assert p2.exists()

                # 2. 先验后记命中：record_hit=False 查到缓存不增 hit_count；显式采纳才增至 1
                async with t_factory() as ts:
                    async with ts.begin():
                        hit = await cache_service.lookup_node_cache(
                            ctx1,
                            ts,
                            canvas_id=canvas_id,
                            node_id="n1",
                            scope_signature_sha256=scope_sig,
                            upstream_plan_sha256=plan_sha,
                            dataset_versions={ds_id: 1},
                            storage_root=storage_root,
                            clock=lambda: base_now + timedelta(seconds=10),
                            record_hit=False,
                        )
                        assert hit is not None
                    row_n1 = await ts.get(AnalysisNodeCache, e1.id)
                    assert row_n1 is not None
                    assert row_n1.hit_count == 0
                async with t_factory() as ts:
                    async with ts.begin():
                        updated = await cache_service.record_node_cache_hits(
                            ts,
                            entry_ids=[e1.id],
                            now=base_now + timedelta(seconds=20),
                        )
                        assert updated == 1
                    row_n1 = await ts.get(AnalysisNodeCache, e1.id)
                    assert row_n1 is not None
                    assert row_n1.hit_count == 1

                async def _store_then_abort(
                    ps_arg: AsyncSession,
                    ts_arg: AsyncSession,
                    *,
                    node_id: str,
                    frame_arg: pl.DataFrame,
                    when: datetime,
                    reason: str,
                    nested: bool = False,
                ) -> None:
                    tx_cm = ts_arg.begin_nested() if nested else ts_arg.begin()
                    async with tx_cm:
                        await cache_service.store_node_cache(
                            ctx1,
                            ts_arg,
                            ps_arg,
                            canvas_id=canvas_id,
                            node_id=node_id,
                            scope_signature_sha256=scope_sig,
                            upstream_plan_sha256=plan_sha,
                            dataset_versions={ds_id: 1},
                            storage_root=storage_root,
                            frame=frame_arg,
                            clock=lambda: when,
                        )
                        raise RuntimeError(reason)

                # 3. 回滚回归 A：覆盖写同一 cache_key 事务回滚 -> 旧文件完好，新文件立即清除
                files_before = _disk_files()
                async with p_factory() as ps, t_factory() as ts:
                    with pytest.raises(RuntimeError, match="abort_overwrite"):
                        await _store_then_abort(
                            ps,
                            ts,
                            node_id="n1",
                            frame_arg=df_small.head(10),
                            when=base_now + timedelta(seconds=30),
                            reason="abort_overwrite",
                        )
                assert p1.exists(), "覆盖写回滚后旧缓存文件不得被删"
                assert _disk_files() == files_before, "回滚新写的 Parquet 必须立刻清理零残留"

                # 4. 回滚回归 B：同事务多节点写缓存第二节点异常回滚 -> 第一节点新写文件立即清除
                async with p_factory() as ps, t_factory() as ts:
                    with pytest.raises(RuntimeError, match="abort_multi"):
                        await _store_then_abort(
                            ps,
                            ts,
                            node_id="n3",
                            frame_arg=df_small,
                            when=base_now + timedelta(seconds=40),
                            reason="abort_multi",
                        )
                assert _disk_files() == files_before

                # 5. 回滚回归 C：嵌套 SAVEPOINT 回滚 -> 仅清理保存点内新文件，外层提交保留外层文件
                async with p_factory() as ps, t_factory() as ts:
                    async with ts.begin():
                        e_outer = await cache_service.store_node_cache(
                            ctx1,
                            ts,
                            ps,
                            canvas_id=canvas_id,
                            node_id="n_outer",
                            scope_signature_sha256=scope_sig,
                            upstream_plan_sha256=plan_sha,
                            dataset_versions={ds_id: 1},
                            storage_root=storage_root,
                            frame=df_small,
                            clock=lambda: base_now + timedelta(seconds=50),
                        )
                        with pytest.raises(RuntimeError, match="abort_savepoint"):
                            await _store_then_abort(
                                ps,
                                ts,
                                node_id="n_inner",
                                frame_arg=df_small,
                                when=base_now + timedelta(seconds=51),
                                reason="abort_savepoint",
                                nested=True,
                            )
                    f_outer = await ts.get(StoredFile, e_outer.stored_file_id)
                    assert f_outer is not None
                    assert (storage_root / f_outer.storage_key).exists()
                    remaining_ids = (await ts.execute(sa.select(AnalysisNodeCache.node_id))).scalars().all()
                    assert "n_outer" in remaining_ids
                    assert "n_inner" not in remaining_ids
                    assert len(_disk_files()) == 3

                # 6. 回滚回归 D：删画布回滚 -> 关联缓存与原 Parquet 全部完好保留
                async def _delete_then_abort(ts_arg: AsyncSession) -> None:
                    async with ts_arg.begin():
                        pairs = await cache_service.detach_canvas_cache_for_delete(ts_arg, canvas_id=canvas_id)
                        assert len(pairs) == 3
                        await cache_service.recycle_detached_cache_files(
                            ts_arg,
                            tenant_id=tenant_id,
                            file_canvas_pairs=pairs,
                            storage_root=storage_root,
                            now=base_now + timedelta(seconds=60),
                        )
                        raise RuntimeError("abort_delete")

                async with t_factory() as ts:
                    with pytest.raises(RuntimeError, match="abort_delete"):
                        await _delete_then_abort(ts)
                assert p1.exists()
                assert p2.exists()
                assert len(_disk_files()) == 3

                # 7. TTL 优先 + LRU 容量淘汰 & 淘汰回滚不丢旧文件 & 单条超限跳过
                # 使用高熵不可压缩哈希串精确控制 Parquet 字节数：big_df ~3.8 KiB、huge_df ~26 KiB
                big_df = pl.DataFrame(
                    {
                        "k": [hashlib.sha256(f"big-{i}".encode()).hexdigest() for i in range(90)],
                        "v": list(range(90)),
                    }
                )
                with patch.object(cache_service, "_get_tenant_cache_max_bytes", return_value=7000):
                    # 7a. 单条自身超过 7000 字节 -> 抛 cache_entry_exceeds_capacity 且零写盘
                    huge_df = pl.DataFrame(
                        {
                            "k": [hashlib.sha256(f"huge-{i}".encode()).hexdigest() for i in range(600)],
                            "v": list(range(600)),
                        }
                    )
                    before_huge = _disk_files()
                    async with p_factory() as ps, t_factory() as ts:
                        with pytest.raises(AppError) as exc_info:
                            async with ts.begin():
                                await cache_service.store_node_cache(
                                    ctx1,
                                    ts,
                                    ps,
                                    canvas_id=canvas_id,
                                    node_id="n_huge",
                                    scope_signature_sha256=scope_sig,
                                    upstream_plan_sha256=plan_sha,
                                    dataset_versions={ds_id: 1},
                                    storage_root=storage_root,
                                    frame=huge_df,
                                    clock=lambda: base_now + timedelta(seconds=70),
                                )
                        assert isinstance(exc_info.value.detail, dict)
                        assert exc_info.value.detail.get("reason") == "cache_entry_exceeds_capacity"
                    assert _disk_files() == before_huge

                    # 7b. 将 n2 标记为已过期，验证淘汰先清过期(n2)再按 LRU(n_outer 最久未命中，n1 有近期命中应优先保留)
                    async with t_factory() as ts, ts.begin():
                        await ts.execute(
                            sa.update(AnalysisNodeCache)
                            .where(AnalysisNodeCache.id == e2.id)
                            .values(expires_at=base_now + timedelta(seconds=65))
                        )
                        # 让 n1 近期命中时间最新
                        await ts.execute(
                            sa.update(AnalysisNodeCache)
                            .where(AnalysisNodeCache.id == e1.id)
                            .values(last_hit_at=base_now + timedelta(seconds=75))
                        )
                    # 淘汰过程若异常回滚，被淘汰候选(p2)不得被物理删除
                    async with p_factory() as ps, t_factory() as ts:
                        with pytest.raises(RuntimeError, match="abort_evict"):
                            await _store_then_abort(
                                ps,
                                ts,
                                node_id="n_evict_rollback",
                                frame_arg=big_df,
                                when=base_now + timedelta(seconds=80),
                                reason="abort_evict",
                            )
                    assert p2.exists(), "容量淘汰事务回滚时原文件必须保留"

                    # 正式提交触发淘汰：n2(已过期) 与最久未命中项被淘汰，n1(最近命中) 保留且总字节 <= 7000
                    async with p_factory() as ps, t_factory() as ts:
                        async with ts.begin():
                            await cache_service.store_node_cache(
                                ctx1,
                                ts,
                                ps,
                                canvas_id=canvas_id,
                                node_id="n_new_cap",
                                scope_signature_sha256=scope_sig,
                                upstream_plan_sha256=plan_sha,
                                dataset_versions={ds_id: 1},
                                storage_root=storage_root,
                                frame=big_df,
                                clock=lambda: base_now + timedelta(seconds=85),
                            )
                        rows_after = (await ts.execute(sa.select(AnalysisNodeCache))).scalars().all()
                        node_ids_after = {r.node_id for r in rows_after}
                        assert "n2" not in node_ids_after, "已过期条目必须最先淘汰"
                        assert "n_new_cap" in node_ids_after
                        assert "n1" in node_ids_after, "近期命中条目应优于未命中条目保留"
                        assert not p2.exists(), "提交后已淘汰条目 Parquet 必须物理删除"

                # 8. 正式删除画布：所有缓存行清零、全部 Parquet 物理删除、租户存储配额归零
                async with t_factory() as ts:
                    async with ts.begin():
                        canvas_row = await ts.get(AnalysisCanvas, canvas_id, with_for_update=True)
                        assert canvas_row is not None
                        pairs = await cache_service.detach_canvas_cache_for_delete(ts, canvas_id=canvas_id)
                        assert len(pairs) >= 1
                        await ts.delete(canvas_row)
                        await ts.flush()
                        purged = await cache_service.recycle_detached_cache_files(
                            ts,
                            tenant_id=tenant_id,
                            file_canvas_pairs=pairs,
                            storage_root=storage_root,
                            now=base_now + timedelta(seconds=90),
                        )
                        assert purged == len(pairs)
                    remaining_cache = (await ts.execute(sa.select(AnalysisNodeCache))).scalars().all()
                    assert remaining_cache == []
                    usage = await ts.get(TenantStorageUsage, 1)
                    assert usage is not None
                    assert usage.used_bytes == 0
                    non_purged = (
                        (await ts.execute(sa.select(StoredFile).where(StoredFile.status != FileStatus.PURGED)))
                        .scalars()
                        .all()
                    )
                    assert non_purged == []
                assert _disk_files() == set()
            finally:
                await t_engine.dispose()
                await p_engine.dispose()

        with bind_config_store(ConfigStore.create_defaults_store(secret_box=SecretBox(generate_encryption_key()))):
            asyncio.run(_verify())


# ──────────────────────────────────────────────────────────────────────────────
# BL-012: 节点目录 API 外存支持标记回归
# ──────────────────────────────────────────────────────────────────────────────


def test_bl012_node_types_api_reports_exact_out_of_core_flags(platform_admin_url: str) -> None:
    """GET /api/v1/tenant/analysis/node-types 返回与单一真相源完全一致的 out_of_core_supported 标记。"""
    with temporary_platform_database(platform_admin_url) as (_p_db, platform_db_url):
        sample = asyncio.run(build_golden_sample(platform_db_url))
        tenant_a = sample.tenants["A"]
        try:
            settings = Settings(
                platform_database_url=SecretStr(platform_db_url),
                migration_database_url=SecretStr(platform_db_url),
                token_signing_key=SecretStr(secrets.token_hex(32)),
                config_encryption_key=SecretStr(generate_encryption_key()),
                app_env=AppEnv.TEST,
                file_storage_root=TEST_STORAGE_ROOT,
            )
            app = create_app(settings=settings)
            with TestClient(app, base_url="https://testserver") as client:
                r1 = client.post(
                    "/api/v1/session/login",
                    json={"login": tenant_a.initial_admin_username, "password": GOLDEN_ACCOUNT_PASSWORD},
                )
                assert r1.status_code == 200, r1.text
                r2 = client.post(
                    "/api/v1/session/tenant",
                    headers=_headers(str(r1.json()["access_token"])),
                    json={"tenant_id": str(tenant_a.tenant_id)},
                )
                assert r2.status_code == 200, r2.text
                token = str(r2.json()["access_token"])
                resp = client.get("/api/v1/tenant/analysis/node-types", headers=_headers(token))
                assert resp.status_code == 200, resp.text
                items = resp.json()["items"]
                by_type = {item["type"]: item["out_of_core_supported"] for item in items}
                assert len(by_type) >= 25
                ooc_true = {k for k, v in by_type.items() if v is True}
                assert ooc_true == set(OOC_SUPPORTED_TYPE_NAMES)
                assert {"convert_type", "clean", "standardize", "formula", "post_calc", "select_rename"} <= ooc_true
                for mem_only in (
                    "excel",
                    "sql",
                    "python",
                    "subflow",
                    "lookup",
                    "org_match",
                    "window_stats",
                    "ts_forecast",
                ):
                    assert by_type[mem_only] is False, mem_only
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


# ──────────────────────────────────────────────────────────────────────────────
# BL-034: 纯 PG18 跨实例公平并发调度、失租/锁超时主动取消与连接池安全回归
# ──────────────────────────────────────────────────────────────────────────────


def test_bl034_pg_fairness_scheduler_cross_instance_lease_loss_lock_timeout_and_pool_safety(
    platform_admin_url: str,
) -> None:
    """实库 PG18 验证纯 PG 跨实例公平调度、防复活/行锁挂起失租通知、RunTracker 主动取消及小连接池防死锁。"""
    with temporary_platform_database(platform_admin_url) as (_p_db, platform_db_url):

        async def _verify() -> None:
            # 1. 缺平台引擎必须立即 Fail-Fast（禁止进程内双轨）
            inst_a = TenantFairnessScheduler(global_max_concurrent=2, instance_id="inst-a")
            inst_b = TenantFairnessScheduler(global_max_concurrent=2, instance_id="inst-b")
            tenant_a, tenant_b = uuid4(), uuid4()

            with pytest.raises(RuntimeError, match="平台数据库 AsyncEngine"):
                async with inst_a.slot(tenant_a, tenant_limit=2, platform_engine=cast(AsyncEngine, None)):
                    pass

            # 使用极小连接池（pool_size=2, max_overflow=0）同时验证不发生连接池耗尽死锁
            engine = create_async_engine(
                platform_db_url,
                pool_size=2,
                max_overflow=0,
                pool_timeout=5.0,
            )
            factory = async_sessionmaker(engine, expire_on_commit=False)
            try:
                # 2. 双实例共享全局并发上限=2、防饿死优先调度与跨实例 snapshot()
                release_a1 = asyncio.Event()
                release_a2 = asyncio.Event()
                a1_entered = asyncio.Event()
                a2_entered = asyncio.Event()
                order: list[str] = []

                async def _hold_a1() -> None:
                    async with inst_a.slot(tenant_a, tenant_limit=2, timeout_seconds=5.0, platform_engine=engine):
                        a1_entered.set()
                        await release_a1.wait()

                async def _hold_a2() -> None:
                    async with inst_a.slot(tenant_a, tenant_limit=2, timeout_seconds=5.0, platform_engine=engine):
                        a2_entered.set()
                        await release_a2.wait()

                async def _wait_a3() -> None:
                    async with inst_a.slot(tenant_a, tenant_limit=2, timeout_seconds=5.0, platform_engine=engine):
                        order.append("A3")

                async def _wait_b1() -> None:
                    async with inst_b.slot(tenant_b, tenant_limit=2, timeout_seconds=5.0, platform_engine=engine):
                        order.append("B1")

                t_a1 = asyncio.create_task(_hold_a1())
                t_a2 = asyncio.create_task(_hold_a2())
                await asyncio.wait_for(asyncio.gather(a1_entered.wait(), a2_entered.wait()), timeout=5.0)

                # inst_b 通过平台库 snapshot() 能立即看见 inst_a 占用的 2 个活跃槽位
                async with factory() as ps:
                    snap = await inst_b.snapshot(ps, tenant_id=tenant_a, effective_tenant_limit=2)
                    assert snap.active_total == 2
                    assert snap.tenant_active == 2
                    assert snap.queued_total == 0

                # 先排 A3 再排 B1；释放 A1 后低负载租户 B1 必须抢先于 A3 获调
                t_a3 = asyncio.create_task(_wait_a3())
                await asyncio.sleep(0.08)
                t_b1 = asyncio.create_task(_wait_b1())
                await asyncio.sleep(0.08)
                release_a1.set()
                await asyncio.wait_for(t_b1, timeout=5.0)
                release_a2.set()
                await asyncio.wait_for(asyncio.gather(t_a1, t_a2, t_a3), timeout=5.0)
                assert order == ["B1", "A3"]

                # 3. 过期租约严禁复活 + 立即触发 on_lease_lost + 由另一实例自动回收
                lost_event = asyncio.Event()
                slot_entered = asyncio.Event()
                release_lost = asyncio.Event()

                async def _victim_expired() -> None:
                    async with inst_a.slot(
                        tenant_a,
                        tenant_limit=1,
                        timeout_seconds=3.0,
                        platform_engine=engine,
                        lease_seconds=0.4,
                        on_lease_lost=lost_event.set,
                    ):
                        slot_entered.set()
                        await release_lost.wait()

                t_victim = asyncio.create_task(_victim_expired())
                await asyncio.wait_for(slot_entered.wait(), timeout=3.0)

                # 直接将平台表中该槽位过期：心跳严禁复活，必须触发 on_lease_lost，且 inst_b 可立即接管
                async with engine.begin() as conn:
                    await conn.execute(
                        sa.update(AnalysisFairnessSlot).values(
                            lease_expires_at=sa.func.clock_timestamp() - sa.func.make_interval(0, 0, 0, 0, 0, 0, 2.0)
                        )
                    )
                await asyncio.wait_for(lost_event.wait(), timeout=2.0)
                async with inst_b.slot(tenant_a, tenant_limit=1, timeout_seconds=1.0, platform_engine=engine):
                    pass
                release_lost.set()
                await asyncio.wait_for(t_victim, timeout=3.0)

                # 4. 续租行锁/连接挂起跨过租约截止时间：asyncio.timeout + clock_timestamp() 准时失租通知
                lock_lost_event = asyncio.Event()
                lock_entered = asyncio.Event()
                release_lock_holder = asyncio.Event()

                async def _victim_locked() -> None:
                    async with inst_a.slot(
                        tenant_a,
                        tenant_limit=1,
                        timeout_seconds=3.0,
                        platform_engine=engine,
                        lease_seconds=0.4,
                        on_lease_lost=lock_lost_event.set,
                    ):
                        lock_entered.set()
                        await lock_lost_event.wait()

                t_locked = asyncio.create_task(_victim_locked())
                await asyncio.wait_for(lock_entered.wait(), timeout=3.0)

                # 用独立直连持 FOR UPDATE 行锁阻塞心跳 UPDATE 超过整个 lease_seconds(0.4s)
                locker_engine = create_async_engine(platform_db_url, pool_size=1, max_overflow=0)
                try:
                    lock_acquired = asyncio.Event()

                    async def _hold_row_lock() -> None:
                        async with locker_engine.begin() as conn:
                            await conn.execute(sa.select(AnalysisFairnessSlot.slot_id).with_for_update())
                            lock_acquired.set()
                            await release_lock_holder.wait()

                    t_locker = asyncio.create_task(_hold_row_lock())
                    await asyncio.wait_for(lock_acquired.wait(), timeout=2.0)
                    # 心跳 UPDATE 被行锁卡住，必须在租约剩余时间内由 asyncio.timeout 封顶并触发 on_lease_lost
                    await asyncio.wait_for(lock_lost_event.wait(), timeout=1.5)
                    release_lock_holder.set()
                    await asyncio.wait_for(t_locker, timeout=2.0)
                    await asyncio.wait_for(t_locked, timeout=2.0)
                finally:
                    await locker_engine.dispose()

                # 5. RunTracker 失租回调立即中止绑定 Job 且 checkpoint() 抛 Cancelled
                dummy_limits = Limits(threshold=5, memory_mb=64, threads=1, timeout_seconds=10.0, max_rows=100)
                dummy_job = Job(dummy_limits)
                tracker = RunTracker(
                    ctx=Mock(spec=TenantContext),
                    db=Mock(spec=AsyncSession),
                    identifier=uuid4(),
                    limits=dummy_limits,
                    canvas=None,
                    candidate=False,
                    platform=Mock(spec=AsyncSession),
                )
                tracker._active_job = dummy_job
                tracker._on_fairness_lease_lost()
                assert dummy_job.cancelled is True
                assert tracker._lease_lost.is_set() is True
                with pytest.raises(Cancelled):
                    await tracker.checkpoint()
            finally:
                await engine.dispose()

        asyncio.run(_verify())


# ──────────────────────────────────────────────────────────────────────────────
# BL-034: 跨实例公开外链 PG18 限流、max_views 耗尽释放配额与有序留存清理回归
# ──────────────────────────────────────────────────────────────────────────────


def test_bl034_shared_public_share_rate_limit_max_views_quota_and_ordered_retention(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """实库 PG18 验证双实例共享外链限流、max_views 耗尽释放套餐配额，以及 ON DELETE RESTRICT 安全二阶段留存清理。"""
    storage_root = tmp_path / "ret_storage"
    storage_root.mkdir(mode=0o700, parents=True)

    with temporary_platform_database(platform_admin_url) as (_p_db, platform_db_url):
        sample = asyncio.run(build_golden_sample(platform_db_url))
        tenant_a = sample.tenants["A"]
        tenant_id = tenant_a.tenant_id
        tenant_code = tenant_a.code
        tenant_db_url = build_tenant_database_url(platform_db_url, tenant_a.database_name).render_as_string(
            hide_password=False
        )
        now = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)

        async def _verify() -> None:
            # 模拟两个独立后端实例各自拥有独立连接池，但共享同一平台 PG18 库
            p_engine_1 = create_platform_engine(platform_db_url)
            p_engine_2 = create_platform_engine(platform_db_url)
            t_engine = create_async_engine(tenant_db_url)
            p_factory_1 = create_platform_session_factory(p_engine_1)
            p_factory_2 = create_platform_session_factory(p_engine_2)
            t_factory = async_sessionmaker(t_engine, expire_on_commit=False)
            try:
                # 将套餐外链上限调至 1 以便实测 max_views 耗尽释放配额
                async with p_factory_1() as ps, ps.begin():
                    plan_row = await ps.get(BillingPlan, sample.plan_id)
                    assert plan_row is not None
                    plan_row.max_analysis_share_links = 1
                # 读取真实员工并创建测试画布 + TenantContext
                canvas_id = uuid4()
                async with t_factory() as ts:
                    emp_row = (
                        await ts.execute(
                            sa.select(Employee).where(Employee.account_id == tenant_a.initial_admin_account_id)
                        )
                    ).scalar_one()
                async with t_factory() as ts, ts.begin():
                    ts.add(
                        AnalysisCanvas(
                            id=canvas_id,
                            name="留存清理测试画布",
                            created_by=emp_row.id,
                            project_id=None,
                            definition={"schema_version": 2, "nodes": [], "edges": []},
                            is_recipe=False,
                            parameters=[],
                            confirmations={},
                            python_provenance={},
                            version=1,
                        )
                    )
                all_perms = frozenset({ANALYSIS_CANVAS_READ, ANALYSIS_CANVAS_EXECUTE, ANALYSIS_CANVAS_MANAGE})
                role = RoleDefinition(
                    role_id="r_analyst",
                    code="analyst",
                    permission_codes=all_perms,
                    data_scope_type=DataScopeType.ALL,
                )
                dept_id = emp_row.primary_department_id
                assert dept_id is not None
                raw_grants = evaluate_effective_grants(
                    AuthorizationInput(
                        employee_id=emp_row.id,
                        departments=DepartmentClosure.from_pairs((dept_id,), ((dept_id, dept_id),)),
                        roles=(role,),
                        assignments=(
                            RoleAssignment(employee_id=emp_row.id, role_id="r_analyst", department_id=dept_id),
                        ),
                        deny_rules=(),
                        plan_permissions=all_perms,
                    )
                )
                ctx1 = TenantContext(
                    tenant_id=tenant_id,
                    tenant_code=tenant_code,
                    tenant_name="第六批测试租户",
                    account_id=emp_row.account_id,
                    employee_id=emp_row.id,
                    session_id=uuid4(),
                    session_version=1,
                    plan_permissions=all_perms,
                    request_id="req-bl034-ret",
                    grants=TenantGrants(raw=raw_grants, plan_permissions=all_perms, policy_version=1),
                )

                ip_hash = hashlib.sha256(b"203.0.113.42").hexdigest()
                # 1. 双实例共享 6 次/分钟限流（实例1 3次 + 实例2 3次成功，第7次返回 429 + Retry-After）
                for idx in range(3):
                    async with p_factory_1() as ps1:
                        await _check_public_share_rate_limit(
                            ps1,
                            tenant_code=tenant_code,
                            client_ip_hash=ip_hash,
                            now=now + timedelta(seconds=idx),
                            headers={},
                            max_requests=6,
                            window_seconds=60,
                        )
                for idx in range(3, 6):
                    async with p_factory_2() as ps2:
                        await _check_public_share_rate_limit(
                            ps2,
                            tenant_code=tenant_code,
                            client_ip_hash=ip_hash,
                            now=now + timedelta(seconds=idx),
                            headers={},
                            max_requests=6,
                            window_seconds=60,
                        )
                resp_headers: dict[str, str] = {}
                with pytest.raises(AppError) as rl_exc:
                    async with p_factory_2() as ps2:
                        await _check_public_share_rate_limit(
                            ps2,
                            tenant_code=tenant_code,
                            client_ip_hash=ip_hash,
                            now=now + timedelta(seconds=10),
                            headers=resp_headers,
                            max_requests=6,
                            window_seconds=60,
                        )
                assert rl_exc.value.code is ErrorCode.RATE_LIMITED
                assert rl_exc.value.headers is not None
                assert int(rl_exc.value.headers["Retry-After"]) >= 1

                # 2. max_views 已耗尽的外链释放套餐配额（套餐 max_analysis_share_links=1）
                target_id = uuid4()
                link_exhausted_id = uuid4()
                link_active_id = uuid4()
                link_revoked_clean_id = uuid4()
                link_expired_kept_id = uuid4()

                def _tok(tag: str) -> str:
                    return hashlib.sha256(f"tok-{tag}".encode()).hexdigest()

                async with p_factory_1() as ps, t_factory() as ts:
                    async with ts.begin():
                        ts.add(
                            AnalysisShareLink(
                                id=link_exhausted_id,
                                target_kind=AnalysisShareTargetKind.DASHBOARD.value,
                                target_id=target_id,
                                target_version=1,
                                title="即将耗尽次数外链",
                                token_hash=_tok("exh"),
                                token_prefix="exh001",
                                max_views=1,
                                view_count=0,
                                expires_at=now + timedelta(days=7),
                                creator_account_id=ctx1.account_id,
                                creator_employee_id=ctx1.employee_id,
                            )
                        )
                    # view_count=0 < max_views=1 时占满 1/1 额度
                    with pytest.raises(AppError) as q_exc:
                        async with ts.begin():
                            await enforce_analysis_share_link_quota(ts, ps, tenant_id, now=now)
                    assert q_exc.value.code is ErrorCode.PLAN_LIMIT_EXCEEDED

                    # 消耗最后 1 次访问（view_count == max_views == 1）后立即释放额度
                    async with ts.begin():
                        await ts.execute(
                            sa.update(AnalysisShareLink)
                            .where(AnalysisShareLink.id == link_exhausted_id)
                            .values(view_count=1, updated_at=now - timedelta(days=40))
                        )
                    async with ts.begin():
                        plan_limits = await enforce_analysis_share_link_quota(ts, ps, tenant_id, now=now)
                        assert plan_limits.max_analysis_share_links == 1

                # 3. 二阶段有序留存清理（ON DELETE RESTRICT 安全）
                old_ts = now - timedelta(days=200)
                recent_ts = now - timedelta(days=2)
                async with p_factory_1() as ps, t_factory() as ts, ts.begin():
                    # (a) 活跃外链 + 近期日志 -> 全部保留
                    ts.add(
                        AnalysisShareLink(
                            id=link_active_id,
                            target_kind=AnalysisShareTargetKind.DASHBOARD.value,
                            target_id=target_id,
                            target_version=1,
                            title="活跃外链",
                            token_hash=_tok("act"),
                            token_prefix="act001",
                            expires_at=now + timedelta(days=10),
                            creator_account_id=ctx1.account_id,
                            creator_employee_id=ctx1.employee_id,
                        )
                    )
                    # (b) 已撤销旧外链 + 仅含过期日志 -> 先清过期日志，再安全删外链（无 RESTRICT 冲突）
                    ts.add(
                        AnalysisShareLink(
                            id=link_revoked_clean_id,
                            target_kind=AnalysisShareTargetKind.DASHBOARD.value,
                            target_id=target_id,
                            target_version=1,
                            title="已撤销旧外链",
                            token_hash=_tok("rev"),
                            token_prefix="rev001",
                            expires_at=now - timedelta(days=100),
                            revoked_at=old_ts,
                            revoked_by_employee_id=ctx1.employee_id,
                            creator_account_id=ctx1.account_id,
                            creator_employee_id=ctx1.employee_id,
                            updated_at=old_ts,
                        )
                    )
                    # (c) 已过期旧外链 + 1条过期日志 + 1条留存期内日志 -> 仅删过期日志，保留外链避免破坏近期日志
                    ts.add(
                        AnalysisShareLink(
                            id=link_expired_kept_id,
                            target_kind=AnalysisShareTargetKind.DASHBOARD.value,
                            target_id=target_id,
                            target_version=1,
                            title="有近期日志的过期外链",
                            token_hash=_tok("exp"),
                            token_prefix="exp001",
                            expires_at=old_ts,
                            creator_account_id=ctx1.account_id,
                            creator_employee_id=ctx1.employee_id,
                            updated_at=old_ts,
                        )
                    )
                    await ts.flush()
                    ts.add_all(
                        [
                            AnalysisShareLinkAccessLog(
                                share_link_id=link_active_id,
                                outcome=AnalysisShareAccessOutcome.ALLOWED.value,
                                accessed_at=recent_ts,
                            ),
                            AnalysisShareLinkAccessLog(
                                share_link_id=link_revoked_clean_id,
                                outcome=AnalysisShareAccessOutcome.ALLOWED.value,
                                accessed_at=old_ts,
                            ),
                            AnalysisShareLinkAccessLog(
                                share_link_id=link_expired_kept_id,
                                outcome=AnalysisShareAccessOutcome.ALLOWED.value,
                                accessed_at=old_ts,
                            ),
                            AnalysisShareLinkAccessLog(
                                share_link_id=link_expired_kept_id,
                                outcome=AnalysisShareAccessOutcome.DENIED.value,
                                denied_reason="expired",
                                accessed_at=recent_ts,
                            ),
                        ]
                    )
                    # 同步种一条已过期节点缓存，验证 tenant retention sweep 一并清理
                    expired_cache = await cache_service.store_node_cache(
                        ctx1,
                        ts,
                        ps,
                        canvas_id=canvas_id,
                        node_id="n_exp",
                        scope_signature_sha256="c" * 64,
                        upstream_plan_sha256="d" * 64,
                        dataset_versions={str(uuid4()): 1},
                        storage_root=storage_root,
                        frame=pl.DataFrame({"a": [1, 2, 3]}),
                        ttl_seconds=60,
                        clock=lambda: old_ts,
                    )
                    expired_sf = await ts.get(StoredFile, expired_cache.stored_file_id)
                    assert expired_sf is not None
                    expired_pq_path = storage_root / expired_sf.storage_key
                    assert expired_pq_path.exists()

                # 直接验证 cleanup_expired_share_links_and_logs 顺序与结果
                cutoff = now - timedelta(days=90)
                async with t_factory() as ts:
                    async with ts.begin():
                        del_logs, del_links = await cleanup_expired_share_links_and_logs(
                            ts,
                            log_cutoff=cutoff,
                            link_cutoff=cutoff,
                        )
                    assert del_logs == 2  # revoked_clean 的旧日志 + expired_kept 的旧日志
                    assert del_links == 1  # 仅 revoked_clean 无残留日志可安全删除
                    remaining_links = set((await ts.execute(sa.select(AnalysisShareLink.id))).scalars().all())
                    assert link_revoked_clean_id not in remaining_links
                    assert {link_active_id, link_expired_kept_id, link_exhausted_id} <= remaining_links

                # 端到端运行 run_tenant_retention_sweep（覆盖过期节点缓存回收）
                from app.tenancy.routing import TenantEnginePool

                pool = TenantEnginePool()
                try:
                    sweep_res = await run_tenant_retention_sweep(
                        p_factory_1,
                        tenant_id=tenant_id,
                        storage_root=storage_root,
                        engine_pool=pool,
                        now=now,
                    )
                    assert sweep_res.node_cache_entries_purged == 1
                    assert not expired_pq_path.exists()
                finally:
                    await pool.dispose_all()

                # 4. 平台库过期调度槽位与限流命中记录清理
                async with p_factory_1() as ps:
                    async with ps.begin():
                        ps.add(
                            AnalysisFairnessSlot(
                                slot_id=uuid4(),
                                tenant_id=tenant_id,
                                instance_id="dead-inst",
                                state="active",
                                tenant_limit=1,
                                enqueue_seq=1,
                                lease_expires_at=now - timedelta(minutes=5),
                            )
                        )
                        ps.add(
                            PublicShareRateLimitHit(
                                bucket_key="stale-bucket",
                                hit_at=now - timedelta(hours=3),
                            )
                        )
                    async with ps.begin():
                        stale_slots = await cleanup_stale_fairness_slots(ps)
                        stale_hits = await cleanup_stale_public_share_rate_limit_hits(ps, now=now)
                    assert stale_slots >= 1
                    assert stale_hits >= 1
            finally:
                await t_engine.dispose()
                await p_engine_2.dispose()
                await p_engine_1.dispose()

        try:
            with bind_config_store(ConfigStore.create_defaults_store(secret_box=SecretBox(generate_encryption_key()))):
                asyncio.run(_verify())
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))
