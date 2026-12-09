"""月度考核标准答案回归测试（INV-6）。

严禁修改本目录下已提交的 expected.json 标准答案来让测试通过；
任何引擎或公式改动都必须保证全部历史月份（2026_10、2026_11）与新月份（2026_12）输出与标准答案 100% 一致，
并验证 2026_12 从只读业务库取数 → Parquet 快照 → 五维校验 → 公式计算 → assessment_results 落库 → 结果查询全链路一致。
"""

from __future__ import annotations

import asyncio
import json
import secrets
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import polars as pl
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from app.auth.guard import get_clock
from app.core.secret_box import SecretBox, generate_encryption_key
from app.core.settings import AppEnv, Settings
from app.db.platform.accounts import PlatformAccount
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.platform.tenants import TenantMembership, TenantMembershipStatus
from app.db.tenant.assessments import (
    AssessmentFormulaVersion,
    AssessmentFormulaVersionStatus,
    AssessmentResult,
    AssessmentRunBatch,
    AssessmentRunBatchStatus,
)
from app.db.tenant.employees import Employee, EmployeeType
from app.engine.formulas import FormulaDefinition
from app.engine.runner import run_assessment
from app.engine.sources import validate_assessment_input, write_parquet_snapshot
from app.main import create_app
from app.modules.assessments.diff import compute_definition_hash
from app.tasks.app import import_task_modules
from app.tasks.outbox_relay import relay_tenant_outbox
from app.tasks.worker import drain_queued_tasks_once
from app.tenancy import TenantEnginePool, open_tenant_session
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import (
    GOLDEN_ACCOUNT_PASSWORD,
    build_golden_sample,
    cleanup_golden_sample,
)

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


@pytest.mark.parametrize("month_dir_name", ["2026_10", "2026_11", "2026_12"])
def test_golden_monthly_assessment_matches_committed_answers(month_dir_name: str, tmp_path: Path) -> None:
    """逐月核对单计划 Polars 计算结果与已签定标准答案完全一致（含中间轨迹与并列排名）。"""
    actual, expected = _run_golden_month(month_dir_name, tmp_path)
    assert actual == expected


def test_running_new_month_does_not_alter_historical_golden_results(tmp_path: Path) -> None:
    """在同一进程内先运行 2026_12 与 2026_11 新方案后再重跑 2026_10 历史基线，历史结果保持 100% 不变。"""
    actual_dec, expected_dec = _run_golden_month("2026_12", tmp_path / "dec")
    actual_nov, expected_nov = _run_golden_month("2026_11", tmp_path / "nov")
    actual_oct, expected_oct = _run_golden_month("2026_10", tmp_path / "oct")
    assert actual_dec == expected_dec
    assert actual_nov == expected_nov
    assert actual_oct == expected_oct


@contextmanager
def _temporary_golden_biz_pg(
    admin_url_raw: str,
    *,
    db_name: str,
    rows: list[dict[str, object]],
    effective_month: str,
) -> Generator[tuple[str, int, str, str, str]]:
    admin_url = make_url(admin_url_raw)
    host = admin_url.host or "127.0.0.1"
    port = int(admin_url.port or 5432)
    ro_user = f"gold_ro_{uuid4().hex[:10]}"
    ro_password = f"GoldRoPass#{uuid4().hex[:12]}"

    admin_engine = create_engine(admin_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
    db_created = False
    user_created = False
    try:
        with admin_engine.connect() as conn:
            conn.execute(text(f'CREATE DATABASE "{db_name}"'))
            db_created = True
            conn.execute(text(f"CREATE ROLE {ro_user} LOGIN PASSWORD '{ro_password}'"))
            user_created = True

        biz_engine = create_engine(admin_url.set(database=db_name), isolation_level="AUTOCOMMIT", poolclass=NullPool)
        try:
            with biz_engine.connect() as conn:
                conn.execute(
                    text(
                        """
                        CREATE TABLE monthly_sales (
                            effective_month VARCHAR(7) NOT NULL,
                            employee_no VARCHAR(32) NOT NULL,
                            department_code VARCHAR(32) NOT NULL,
                            sales_actual DOUBLE PRECISION NOT NULL,
                            sales_target DOUBLE PRECISION NOT NULL,
                            bonus_points DOUBLE PRECISION,
                            collected_amount DOUBLE PRECISION NOT NULL,
                            billed_amount DOUBLE PRECISION NOT NULL,
                            defect_actual DOUBLE PRECISION NOT NULL,
                            defect_target DOUBLE PRECISION NOT NULL
                        )
                        """
                    )
                )
                for row in rows:
                    conn.execute(
                        text(
                            """
                            INSERT INTO monthly_sales (
                                effective_month, employee_no, department_code,
                                sales_actual, sales_target, bonus_points,
                                collected_amount, billed_amount, defect_actual, defect_target
                            ) VALUES (
                                :effective_month, :employee_no, :department_code,
                                :sales_actual, :sales_target, :bonus_points,
                                :collected_amount, :billed_amount, :defect_actual, :defect_target
                            )
                            """
                        ),
                        {"effective_month": effective_month, **row},
                    )
                conn.execute(text(f'GRANT CONNECT ON DATABASE "{db_name}" TO {ro_user}'))
                conn.execute(text(f"GRANT USAGE ON SCHEMA public TO {ro_user}"))
                conn.execute(text(f"GRANT SELECT ON ALL TABLES IN SCHEMA public TO {ro_user}"))
        finally:
            biz_engine.dispose()

        yield host, port, db_name, ro_user, ro_password
    finally:
        with admin_engine.connect() as conn:
            if db_created:
                conn.execute(
                    text(
                        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                        "WHERE datname = :db AND pid <> pg_backend_pid()"
                    ),
                    {"db": db_name},
                )
                conn.execute(text(f'DROP DATABASE IF EXISTS "{db_name}"'))
            if user_created:
                conn.execute(text(f"DROP ROLE IF EXISTS {ro_user}"))
        admin_engine.dispose()


def test_golden_2026_12_end_to_end_fetch_calculate_persist_matches_committed_answers(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """2026_12 端到端标准答案回归：只读 PG 取数 -> Parquet 快照 -> 校验 -> 计算 -> 落库 -> 结果查询完全一致。"""
    month_dir = GOLDEN_DIR / "2026_12"
    formula = FormulaDefinition.model_validate_json((month_dir / "formula.json").read_text(encoding="utf-8"))
    raw_rows = json.loads((month_dir / "input.json").read_text(encoding="utf-8"))
    expected = json.loads((month_dir / "expected.json").read_text(encoding="utf-8"))
    now = datetime.now(UTC)

    with (
        temporary_platform_database(platform_admin_url) as (_p_db, p_url),
        _temporary_golden_biz_pg(
            platform_admin_url,
            db_name=f"gold_dec_{uuid4().hex[:8]}",
            rows=raw_rows,
            effective_month="2026-12",
        ) as (biz_host, biz_port, biz_db, biz_user, biz_pwd),
    ):
        sample = asyncio.run(build_golden_sample(p_url))
        try:
            tenant_a = sample.tenants["A"]
            dept_north_id = tenant_a.departments["sales_1"]
            dept_south_id = tenant_a.departments["sales_2"]

            # 预置 6 名对应工号的有效成员员工（SALES_NORTH -> sales_1, SALES_SOUTH -> sales_2）
            emp_specs = [
                ("E101", "北一甲", dept_north_id),
                ("E102", "北一乙", dept_north_id),
                ("E103", "北一丙", dept_north_id),
                ("E201", "南二丁", dept_south_id),
                ("E202", "南二戊", dept_south_id),
                ("E203", "南二己", dept_south_id),
            ]

            async def _seed_members() -> None:
                p_eng = create_platform_engine(p_url)
                p_fac = create_platform_session_factory(p_eng)
                pool = TenantEnginePool()
                try:
                    async with p_fac() as p_s:
                        acc_ids: dict[str, UUID] = {}
                        for emp_no, display_name, _dept_id in emp_specs:
                            acc_id = uuid4()
                            p_s.add(
                                PlatformAccount(
                                    id=acc_id,
                                    username=f"gold_{emp_no.lower()}_{uuid4().hex[:6]}",
                                    display_name=display_name,
                                    email=f"gold_{emp_no.lower()}_{uuid4().hex[:6]}@example.com",
                                    password_hash="not-used-in-login",
                                    password_change_required=False,
                                )
                            )
                            p_s.add(
                                TenantMembership(
                                    tenant_id=tenant_a.tenant_id,
                                    account_id=acc_id,
                                    status=TenantMembershipStatus.ACTIVE,
                                )
                            )
                            acc_ids[emp_no] = acc_id
                        await p_s.commit()

                    async with (
                        p_fac() as p_s2,
                        open_tenant_session(tenant_a.tenant_id, platform_session=p_s2, engine_pool=pool) as t_s,
                    ):
                        for emp_no, display_name, dept_id in emp_specs:
                            t_s.add(
                                Employee(
                                    id=uuid4(),
                                    account_id=acc_ids[emp_no],
                                    employee_type=EmployeeType.MEMBER.value,
                                    employee_no=emp_no,
                                    display_name=display_name,
                                    primary_department_id=dept_id,
                                    phone=f"1380013{emp_no[1:]}0",
                                )
                            )
                        await t_s.commit()
                finally:
                    await pool.dispose_all()
                    await p_eng.dispose()

            asyncio.run(_seed_members())

            storage_root = tmp_path / "storage"
            storage_root.mkdir(parents=True, exist_ok=True)
            enc_key = generate_encryption_key()
            settings = Settings(
                platform_database_url=SecretStr(p_url),
                token_signing_key=SecretStr(secrets.token_hex(32)),
                config_encryption_key=SecretStr(enc_key),
                app_env=AppEnv.TEST,
                file_storage_root=storage_root,
            )
            app = create_app(settings=settings)
            app.dependency_overrides[get_clock] = lambda: lambda: now

            with TestClient(app) as client:
                r1 = client.post(
                    "/api/v1/session/login",
                    json={"login": tenant_a.initial_admin_username, "password": GOLDEN_ACCOUNT_PASSWORD},
                )
                assert r1.status_code == 200
                r2 = client.post(
                    "/api/v1/session/tenant",
                    headers={"Authorization": f"Bearer {r1.json()['access_token']}"},
                    json={"tenant_id": str(tenant_a.tenant_id)},
                )
                assert r2.status_code == 200
                tok = str(r2.json()["access_token"])
                headers = {"Authorization": f"Bearer {tok}"}

                # 1) 创建数据源、考核方案、取数配置与已发布 2026-12 公式
                r_ds = client.post(
                    "/api/v1/tenant/data-sources",
                    headers=headers,
                    json={
                        "code": "golden_sales_dec",
                        "name": "2026-12 标准答案只读库",
                        "db_kind": "postgresql",
                        "host": biz_host,
                        "port": biz_port,
                        "database_name": biz_db,
                        "schema_name": "public",
                        "username": biz_user,
                        "password": biz_pwd,
                        "ssl_mode": "disable",
                        "allowed_tables": ["monthly_sales"],
                    },
                )
                assert r_ds.status_code == 201, r_ds.text
                ds_id = r_ds.json()["id"]

                r_scheme = client.post(
                    "/api/v1/tenant/assessments/schemes",
                    headers=headers,
                    json={
                        "code": "golden_sales_dec",
                        "name": "2026-12 销售考核标准答案方案",
                        "department_id": str(tenant_a.departments["east"]),
                        "default_data_source_id": ds_id,
                    },
                )
                assert r_scheme.status_code == 201, r_scheme.text
                scheme_id = r_scheme.json()["id"]

                r_fc = client.put(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/fetch-config",
                    headers=headers,
                    json={
                        "expected_version": 1,
                        "data_source_id": ds_id,
                        "fetch_sql": (
                            "SELECT employee_no, department_code, sales_actual, sales_target, bonus_points, "
                            "collected_amount, billed_amount, defect_actual, defect_target "
                            "FROM monthly_sales WHERE effective_month = $effective_month ORDER BY employee_no ASC"
                        ),
                    },
                )
                assert r_fc.status_code == 200, r_fc.text

                r_ver = client.post(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/versions",
                    headers=headers,
                    json={
                        "effective_month": "2026-12",
                        "formula_definition": formula.model_dump(mode="json"),
                    },
                )
                assert r_ver.status_code == 201, r_ver.text
                ver_id = UUID(r_ver.json()["id"])

                async def _publish_ver() -> None:
                    p_eng = create_platform_engine(p_url)
                    p_fac = create_platform_session_factory(p_eng)
                    pool = TenantEnginePool()
                    try:
                        async with (
                            p_fac() as p_s,
                            open_tenant_session(tenant_a.tenant_id, platform_session=p_s, engine_pool=pool) as t_s,
                        ):
                            ver = (
                                await t_s.execute(
                                    select(AssessmentFormulaVersion).where(AssessmentFormulaVersion.id == ver_id)
                                )
                            ).scalar_one()
                            d_hash = compute_definition_hash(formula)
                            ver.definition_hash = d_hash
                            ver.confirmed_metric_codes = [m.code for m in formula.metrics]
                            ver.trial_passed = True
                            ver.trial_passed_hash = d_hash
                            ver.status = AssessmentFormulaVersionStatus.PUBLISHED.value
                            ver.published_at = now
                            ver.published_approval_id = uuid4()
                            await t_s.commit()
                    finally:
                        await pool.dispose_all()
                        await p_eng.dispose()

                asyncio.run(_publish_ver())

                # 2) 发起 2026-12 月度计算并通过发件箱 + Procrastinate Worker 全链路执行落库
                r_launch = client.post(
                    "/api/v1/tenant/assessments/runs",
                    headers=headers,
                    json={"scheme_id": scheme_id, "assessment_month": "2026-12"},
                )
                assert r_launch.status_code == 202, r_launch.text
                batch_id = UUID(r_launch.json()["id"])

                async def _drain_all() -> None:
                    import_task_modules()
                    p_eng = create_platform_engine(p_url)
                    p_fac = create_platform_session_factory(p_eng)
                    pool = TenantEnginePool()
                    try:
                        relay_res = await relay_tenant_outbox(tenant_a.tenant_id, p_fac, engine_pool=pool)
                        assert relay_res.relayed_count >= 1
                    finally:
                        await pool.dispose_all()
                        await p_eng.dispose()
                    await drain_queued_tasks_once(
                        p_url,
                        file_storage_root=storage_root,
                        secret_box=SecretBox(enc_key),
                        app_env=AppEnv.TEST,
                    )

                asyncio.run(_drain_all())

                # 3) 校验 DB 落库行与 2026_12/expected.json 100% 一致（含 is_current=True 与逐指标中间值）
                async def _verify_db_rows() -> None:
                    p_eng = create_platform_engine(p_url)
                    p_fac = create_platform_session_factory(p_eng)
                    pool = TenantEnginePool()
                    try:
                        async with (
                            p_fac() as p_s,
                            open_tenant_session(tenant_a.tenant_id, platform_session=p_s, engine_pool=pool) as t_s,
                        ):
                            batch = (
                                await t_s.execute(select(AssessmentRunBatch).where(AssessmentRunBatch.id == batch_id))
                            ).scalar_one()
                            assert batch.status == AssessmentRunBatchStatus.SUCCEEDED.value
                            assert batch.is_current is True

                            db_results = list(
                                (
                                    await t_s.execute(
                                        select(AssessmentResult)
                                        .where(AssessmentResult.batch_id == batch_id)
                                        .order_by(AssessmentResult.rank.asc(), AssessmentResult.employee_no.asc())
                                    )
                                )
                                .scalars()
                                .all()
                            )
                            assert len(db_results) == expected["row_count"]
                            for db_row, exp_rec in zip(db_results, expected["records"], strict=True):
                                assert db_row.employee_no == exp_rec["employee_no"]
                                assert float(db_row.total_score) == exp_rec["total_score"]
                                assert db_row.rank == exp_rec["overall_rank"]
                                assert db_row.department_rank == exp_rec["department_rank"]
                                persisted_metrics = [
                                    {
                                        "metric_code": m["metric_code"],
                                        "metric_name": m["metric_name"],
                                        "raw_values": m["raw_values"],
                                        "achievement_rate": m["achievement_rate"],
                                        "unclamped_score": m["unclamped_score"],
                                        "final_metric_score": m["final_metric_score"],
                                        "weight": m["weight"],
                                        "weighted_score": m["weighted_score"],
                                    }
                                    for m in db_row.metric_details
                                ]
                                assert persisted_metrics == exp_rec["metrics"]
                    finally:
                        await pool.dispose_all()
                        await p_eng.dispose()

                asyncio.run(_verify_db_rows())

                # 4) 校验结果查询接口默认命中当前生效批次且输出与标准答案一致
                r_res = client.get(
                    "/api/v1/tenant/assessments/results",
                    headers=headers,
                    params={"scheme_id": scheme_id, "assessment_month": "2026-12"},
                )
                assert r_res.status_code == 200, r_res.text
                body = r_res.json()
                assert body["total"] == expected["row_count"]
                assert body["active_batch"]["id"] == str(batch_id)
                assert body["active_batch"]["is_current"] is True
                for item, exp_rec in zip(body["items"], expected["records"], strict=True):
                    assert item["employee_no"] == exp_rec["employee_no"]
                    assert item["total_score"] == exp_rec["total_score"]
                    assert item["rank"] == exp_rec["overall_rank"]
                    assert item["department_rank"] == exp_rec["department_rank"]
                    assert len(item["metric_summaries"]) == len(exp_rec["metrics"])
                    for m_sum, exp_m in zip(item["metric_summaries"], exp_rec["metrics"], strict=True):
                        assert m_sum["metric_code"] == exp_m["metric_code"]
                        assert m_sum["final_metric_score"] == exp_m["final_metric_score"]
                        assert m_sum["weighted_score"] == exp_m["weighted_score"]
        finally:
            asyncio.run(cleanup_golden_sample(sample))
