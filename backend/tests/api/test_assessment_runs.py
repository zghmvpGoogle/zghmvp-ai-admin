"""月度考核正式计算批次集成测试（真实 PG 18 只读业务库 + 租户发件箱 + Procrastinate Worker，#213）。

覆盖：
1. 发起前置校验：无已发布公式拒绝、缺失取数配置拒绝、已归档方案拒绝、同方案同月份并发发起拒绝（含 DB 部分唯一索引）；
2. 完整成功闭环：经 tenant_outbox -> outbox_relay -> task_dispatches -> Procrastinate worker 完成取数、
   写租户命名空间 Parquet 输入快照（验证落盘 SHA-256 与行数）、五维输入校验、公式引擎计算、
   记录各阶段耗时与审计日志；
3. 各类输入校验失败与失败处理：
   - 缺少必填列、数值超范围/空值、重复工号、未匹配系统有效成员工号（含已停用成员工号）、较上月人数/总量异常波动；
   - 失败时停止计算、保留结构化中文问题清单、不触碰既有当前生效批次（is_current=True）、
     向发起人与方案负责人发送站内通知（同一人去重）、同步更新任务中心失败状态；
4. 权限边界与跨租户隔离：
   - 仅 assessment:run:execute 权限角色可发起与查看授权域内方案批次；无权限或域外方案返回 403/404；
   - 服务账号硬天花板禁止授权 assessment:run:execute；
   - 跨租户（租户 B 访问租户 A 批次/方案）严格返回 404 且零信息泄露。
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

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.pool import NullPool

from app.auth.guard import get_clock
from app.auth.permissions import ASSESSMENT_RUN_EXECUTE
from app.auth.service_keys import is_service_account_forbidden_permission
from app.auth.tenant_audit import TenantAuditAction
from app.core.errors import ErrorCode
from app.core.secret_box import SecretBox, generate_encryption_key
from app.core.settings import AppEnv, Settings
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.platform.task_dispatches import TaskDispatch
from app.db.platform.tenants import TenantMembership, TenantMembershipStatus
from app.db.tenant.assessments import (
    AssessmentFormulaVersion,
    AssessmentFormulaVersionStatus,
    AssessmentRunBatch,
    AssessmentRunBatchStatus,
)
from app.db.tenant.audit import TenantAuditEvent
from app.db.tenant.employees import Employee, EmployeeType
from app.db.tenant.notifications import Notification
from app.engine.formulas import FormulaDefinition
from app.engine.sources.snapshot import compute_file_sha256
from app.main import create_app
from app.modules.assessments.diff import compute_definition_hash
from app.modules.assessments.schemas import ASSESSMENT_RUN_EXECUTE_TASK_NAME
from app.notifications.links import LinkTarget
from app.notifications.templates import TemplateCode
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

GOLDEN_OCT_DIR = Path(__file__).resolve().parents[1] / "golden" / "2026_10"


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _login_tenant(client: TestClient, *, username: str, tenant_id: UUID) -> str:
    client.cookies.clear()
    r1 = client.post("/api/v1/session/login", json={"login": username, "password": GOLDEN_ACCOUNT_PASSWORD})
    assert r1.status_code == 200, r1.text
    r2 = client.post(
        "/api/v1/session/tenant",
        headers=_auth(r1.json()["access_token"]),
        json={"tenant_id": str(tenant_id)},
    )
    assert r2.status_code == 200, r2.text
    client.cookies.clear()
    return str(r2.json()["access_token"])


def _make_settings(p_url: str, signing_key: str, enc_key: str, storage_root: Path) -> Settings:
    return Settings(
        platform_database_url=SecretStr(p_url),
        token_signing_key=SecretStr(signing_key),
        config_encryption_key=SecretStr(enc_key),
        app_env=AppEnv.TEST,
        file_storage_root=storage_root,
    )


@contextmanager
def _temporary_readonly_biz_pg(
    admin_url_raw: str,
    *,
    db_name: str,
    init_sql: list[str],
) -> Generator[tuple[str, int, str, str, str]]:
    """在真实 PostgreSQL 18 上创建独立业务库与只读账号，测试结束后强制清理。"""
    admin_url = make_url(admin_url_raw)
    host = admin_url.host or "127.0.0.1"
    port = int(admin_url.port or 5432)
    ro_user = f"run_ro_{uuid4().hex[:10]}"
    ro_password = f"RunRoPass#{uuid4().hex[:12]}"

    admin_engine = create_engine(admin_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
    db_created = False
    role_created = False
    try:
        with admin_engine.connect() as conn:
            conn.execute(text(f"CREATE ROLE \"{ro_user}\" LOGIN PASSWORD '{ro_password}'"))
            role_created = True
            conn.execute(text(f'CREATE DATABASE "{db_name}"'))
            db_created = True

        target_engine = create_engine(admin_url.set(database=db_name), poolclass=NullPool)
        try:
            with target_engine.begin() as tconn:
                for stmt in init_sql:
                    tconn.execute(text(stmt))
                tconn.execute(text(f'GRANT USAGE ON SCHEMA public TO "{ro_user}"'))
                tconn.execute(text(f'GRANT SELECT ON ALL TABLES IN SCHEMA public TO "{ro_user}"'))
        finally:
            target_engine.dispose()

        yield host, port, db_name, ro_user, ro_password
    finally:
        with admin_engine.connect() as conn:
            if db_created:
                conn.execute(text(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)'))
            if role_created:
                conn.execute(text(f'DROP ROLE IF EXISTS "{ro_user}"'))
        admin_engine.dispose()


def _exec_biz_sql(admin_url_raw: str, *, db_name: str, statements: list[str]) -> None:
    admin_url = make_url(admin_url_raw)
    target_engine = create_engine(admin_url.set(database=db_name), poolclass=NullPool)
    try:
        with target_engine.begin() as conn:
            for stmt in statements:
                conn.execute(text(stmt))
    finally:
        target_engine.dispose()


async def _seed_published_formula_version(
    platform_url: str,
    *,
    tenant_id: UUID,
    scheme_id: UUID,
    creator_account_id: UUID,
    formula: FormulaDefinition,
    now: datetime,
) -> UUID:
    p_engine = create_platform_engine(platform_url)
    p_factory = create_platform_session_factory(p_engine)
    pool = TenantEnginePool()
    try:
        async with (
            p_factory() as p_sess,
            open_tenant_session(tenant_id, platform_session=p_sess, engine_pool=pool, now=now) as t_sess,
        ):
            creator_emp_id = (
                await t_sess.execute(select(Employee.id).where(Employee.account_id == creator_account_id))
            ).scalar_one()
            def_hash = compute_definition_hash(formula)
            ver = AssessmentFormulaVersion(
                id=uuid4(),
                scheme_id=scheme_id,
                effective_month=formula.effective_month,
                version_no=1,
                status=AssessmentFormulaVersionStatus.PUBLISHED.value,
                formula_definition=formula.model_dump(mode="json"),
                definition_hash=def_hash,
                confirmed_metric_codes=[m.code for m in formula.metrics],
                trial_passed=True,
                trial_passed_hash=def_hash,
                published_at=now,
                published_approval_id=uuid4(),
                row_version=1,
                created_by_employee_id=creator_emp_id,
                created_at=now,
                updated_at=now,
            )
            t_sess.add(ver)
            await t_sess.commit()
            return ver.id
    finally:
        await pool.dispose_all()
        await p_engine.dispose()


async def _relay_and_drain(
    platform_url: str,
    *,
    tenant_id: UUID,
    storage_root: Path,
    enc_key: str,
) -> None:
    import_task_modules()
    p_eng = create_platform_engine(platform_url)
    p_fac = create_platform_session_factory(p_eng)
    pool = TenantEnginePool()
    try:
        relay_res = await relay_tenant_outbox(tenant_id, p_fac, engine_pool=pool)
        assert relay_res.relayed_count >= 1
    finally:
        await pool.dispose_all()
        await p_eng.dispose()
    await drain_queued_tasks_once(
        platform_url,
        file_storage_root=storage_root,
        secret_box=SecretBox(enc_key),
        app_env=AppEnv.TEST,
    )


async def _get_active_member_employee_nos(platform_url: str, *, tenant_id: UUID) -> list[tuple[UUID, UUID, str]]:
    """返回租户内有效成员员工的 (employee_id, account_id, employee_no) 列表。"""
    p_eng = create_platform_engine(platform_url)
    p_fac = create_platform_session_factory(p_eng)
    pool = TenantEnginePool()
    try:
        async with (
            p_fac() as p_sess,
            open_tenant_session(tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
        ):
            active_acc_ids = tuple(
                (
                    await p_sess.execute(
                        select(TenantMembership.account_id).where(
                            TenantMembership.tenant_id == tenant_id,
                            TenantMembership.status == TenantMembershipStatus.ACTIVE,
                        )
                    )
                )
                .scalars()
                .all()
            )
            rows = (
                await t_sess.execute(
                    select(Employee.id, Employee.account_id, Employee.employee_no)
                    .where(
                        Employee.employee_type == EmployeeType.MEMBER.value,
                        Employee.account_id.in_(active_acc_ids),
                        Employee.employee_no.is_not(None),
                    )
                    .order_by(Employee.employee_no.asc())
                )
            ).all()
            return [(r[0], r[1], str(r[2])) for r in rows if r[1] is not None]
    finally:
        await pool.dispose_all()
        await p_eng.dispose()


def _create_role_and_assign(
    client: TestClient,
    *,
    admin_token: str,
    role_code: str,
    role_name: str,
    permission_codes: list[str],
    data_scope: dict[str, object],
    employee_id: str,
    assign_department_id: str,
) -> None:
    r_role = client.post(
        "/api/v1/tenant/roles",
        headers=_auth(admin_token),
        json={
            "code": role_code,
            "name": role_name,
            "data_scope": data_scope,
            "permission_codes": permission_codes,
        },
    )
    assert r_role.status_code == 201, r_role.text
    role_id = r_role.json()["role_id"]
    r_assign = client.post(
        "/api/v1/tenant/roles/assignments",
        headers=_auth(admin_token),
        json={"employee_id": employee_id, "role_id": role_id, "department_id": assign_department_id},
    )
    assert r_assign.status_code == 201, r_assign.text


def test_assessment_run_execute_permission_service_account_forbidden() -> None:
    """assessment:run:execute 纳入服务账号硬权限天花板，禁止授予服务账号。"""
    assert is_service_account_forbidden_permission(ASSESSMENT_RUN_EXECUTE) is True


def test_assessment_monthly_run_e2e_pipeline_validations_notifications_and_isolation(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """全链路验证月度正式计算：前置拦截、异步取数与快照、五维校验失败通知、并发互斥与跨租户隔离。"""
    now = datetime(2026, 12, 12, 10, 0, 0, tzinfo=UTC)
    enc_key = generate_encryption_key()
    storage_root = tmp_path / "files"
    storage_root.mkdir()

    biz_db_name = f"biz_runs_{uuid4().hex[:8]}"
    biz_init_sql = [
        """
        CREATE TABLE monthly_sales (
            effective_month VARCHAR(7) NOT NULL,
            employee_no VARCHAR(32) NOT NULL,
            department_code VARCHAR(32) NOT NULL,
            sales_actual DOUBLE PRECISION NOT NULL,
            sales_target DOUBLE PRECISION NOT NULL,
            collected_amount DOUBLE PRECISION NOT NULL,
            billed_amount DOUBLE PRECISION NOT NULL,
            bonus_points DOUBLE PRECISION NOT NULL
        )
        """,
    ]

    with (
        _temporary_readonly_biz_pg(platform_admin_url, db_name=biz_db_name, init_sql=biz_init_sql) as (
            pg_host,
            pg_port,
            pg_db,
            pg_user,
            pg_pass,
        ),
        temporary_platform_database(platform_admin_url) as (_p_db, p_url),
    ):
        sample = asyncio.run(build_golden_sample(p_url))
        try:
            ta = sample.tenants["A"]
            tb = sample.tenants["B"]
            members = asyncio.run(_get_active_member_employee_nos(p_url, tenant_id=ta.tenant_id))
            assert len(members) >= 4
            emp_nos = [m[2] for m in members]
            emp1_no, emp2_no, emp3_no, emp4_no = emp_nos[0], emp_nos[1], emp_nos[2], emp_nos[3]

            # 写入 2026-10 正常输入数据（4 名真实有效成员员工）
            _exec_biz_sql(
                platform_admin_url,
                db_name=biz_db_name,
                statements=[
                    f"""
                    INSERT INTO monthly_sales VALUES
                    ('2026-10', '{emp1_no}', 'SALES_EAST', 120000, 100000, 96000, 100000, 2.0),
                    ('2026-10', '{emp2_no}', 'SALES_EAST', 100000, 100000, 92000, 100000, 0.0),
                    ('2026-10', '{emp3_no}', 'SALES_WEST',  90000, 100000, 88000, 100000, 1.0),
                    ('2026-10', '{emp4_no}', 'SALES_WEST', 110000, 100000, 95000, 100000, 0.0)
                    """
                ],
            )

            settings = _make_settings(p_url, secrets.token_hex(32), enc_key, storage_root)
            app_inst = create_app(settings=settings)
            app_inst.dependency_overrides[get_clock] = lambda: lambda: now

            with TestClient(app_inst) as client:
                admin_tok = _login_tenant(client, username=ta.initial_admin_username, tenant_id=ta.tenant_id)
                tb_admin_tok = _login_tenant(client, username=tb.initial_admin_username, tenant_id=tb.tenant_id)

                # 校验租户管理员菜单包含「计算批次」
                r_me = client.get("/api/v1/session/me", headers=_auth(admin_tok))
                assert r_me.status_code == 200
                assert any(
                    m["key"] == "tenant.assessment.runs" and m["path"] == "/assessment/runs"
                    for m in r_me.json()["menus"]
                )

                # 1) 创建只读业务数据源 & 考核方案（方案归属总部，方案负责人为初始管理员）
                r_ds = client.post(
                    "/api/v1/tenant/data-sources",
                    headers=_auth(admin_tok),
                    json={
                        "code": "sales_run_dw",
                        "name": "月度计算业务只读库",
                        "db_kind": "postgresql",
                        "host": pg_host,
                        "port": pg_port,
                        "database_name": pg_db,
                        "schema_name": "public",
                        "username": pg_user,
                        "password": pg_pass,
                        "ssl_mode": "disable",
                        "allowed_tables": ["monthly_sales"],
                    },
                )
                assert r_ds.status_code == 201, r_ds.text
                ds_id = r_ds.json()["id"]

                hq_dept_id = str(ta.departments["east"])
                finance_dept_id = str(ta.departments["finance"])
                r_scheme = client.post(
                    "/api/v1/tenant/assessments/schemes",
                    headers=_auth(admin_tok),
                    json={
                        "code": "sales_monthly_calc",
                        "name": "销售部月度正式考核方案",
                        "department_id": hq_dept_id,
                        "default_data_source_id": ds_id,
                    },
                )
                assert r_scheme.status_code == 201, r_scheme.text
                scheme_id = r_scheme.json()["id"]
                scheme_ver = r_scheme.json()["version"]

                # 2) 前置拦截 A：未配置取数配置拒绝发起
                r_no_cfg = client.post(
                    "/api/v1/tenant/assessments/runs",
                    headers=_auth(admin_tok),
                    json={"scheme_id": scheme_id, "assessment_month": "2026-10"},
                )
                assert r_no_cfg.status_code == 409, r_no_cfg.text
                assert r_no_cfg.json()["code"] == ErrorCode.ASSESSMENT_STATE_CONFLICT.value
                assert r_no_cfg.json()["detail"]["reason"] == "fetch_config_not_configured"

                # 保存取数配置
                valid_sql = (
                    "SELECT employee_no, department_code, sales_actual, sales_target, "
                    "collected_amount, billed_amount, bonus_points "
                    "FROM monthly_sales WHERE effective_month = $effective_month ORDER BY employee_no ASC"
                )
                r_put_cfg = client.put(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/fetch-config",
                    headers=_auth(admin_tok),
                    json={
                        "expected_version": scheme_ver,
                        "data_source_id": ds_id,
                        "fetch_sql": valid_sql,
                    },
                )
                assert r_put_cfg.status_code == 200, r_put_cfg.text
                scheme_ver = r_put_cfg.json()["scheme_version"]

                # 3) 前置拦截 B：无已发布公式版本（或生效月份晚于计算月份）拒绝发起
                r_no_formula = client.post(
                    "/api/v1/tenant/assessments/runs",
                    headers=_auth(admin_tok),
                    json={"scheme_id": scheme_id, "assessment_month": "2026-10"},
                )
                assert r_no_formula.status_code == 409, r_no_formula.text
                assert r_no_formula.json()["code"] == ErrorCode.ASSESSMENT_STATE_CONFLICT.value
                assert r_no_formula.json()["detail"]["reason"] == "no_published_formula"

                # 写入 2026-10 已发布公式版本（含环比波动阈值）
                formula_raw = json.loads((GOLDEN_OCT_DIR / "formula.json").read_text(encoding="utf-8"))
                formula_raw["validation"]["max_headcount_drift_ratio"] = 0.25
                formula_raw["validation"]["metric_sum_drift_thresholds"] = {"sales_actual": 0.25}
                formula_oct = FormulaDefinition.model_validate(formula_raw)
                ver_oct_id = asyncio.run(
                    _seed_published_formula_version(
                        p_url,
                        tenant_id=ta.tenant_id,
                        scheme_id=UUID(scheme_id),
                        creator_account_id=ta.initial_admin_account_id,
                        formula=formula_oct,
                        now=now,
                    )
                )

                # 计算月份早于已发布公式生效月份（2026-09 < 2026-10）仍应拒绝
                r_earlier_month = client.post(
                    "/api/v1/tenant/assessments/runs",
                    headers=_auth(admin_tok),
                    json={"scheme_id": scheme_id, "assessment_month": "2026-09"},
                )
                assert r_earlier_month.status_code == 409
                assert r_earlier_month.json()["detail"]["reason"] == "no_published_formula"

                # 4) 授予一名独立计算发起人（李华，仅持有 assessment:run:execute，不持有 scheme:read）全租户计算权
                op_user = sample.accounts["李华"]
                op_emp_id = str(op_user.employee_ids_by_tenant["A"])
                _create_role_and_assign(
                    client,
                    admin_token=admin_tok,
                    role_code="assessment_runner_all",
                    role_name="考核计算专员",
                    permission_codes=[ASSESSMENT_RUN_EXECUTE],
                    data_scope={"type": "all"},
                    employee_id=op_emp_id,
                    assign_department_id=hq_dept_id,
                )
                op_tok = _login_tenant(client, username=op_user.username, tenant_id=ta.tenant_id)

                # 计算专员可通过 scheme-options 获取方案清单（无需 assessment:scheme:read）
                r_opts = client.get("/api/v1/tenant/assessments/runs/scheme-options", headers=_auth(op_tok))
                assert r_opts.status_code == 200, r_opts.text
                opts = r_opts.json()["items"]
                assert len(opts) == 1
                assert opts[0]["id"] == scheme_id
                assert opts[0]["fetch_configured"] is True
                assert opts[0]["latest_published_effective_month"] == "2026-10"

                # 5) 正常发起 2026-10 计算批次 & 校验同方案同月份并发拦截
                r_launch1 = client.post(
                    "/api/v1/tenant/assessments/runs",
                    headers=_auth(op_tok),
                    json={"scheme_id": scheme_id, "assessment_month": "2026-10"},
                )
                assert r_launch1.status_code == 202, r_launch1.text
                batch1 = r_launch1.json()
                batch1_id = batch1["id"]
                assert batch1["status"] == "queued"
                assert batch1["formula_version_id"] == str(ver_oct_id)
                assert batch1["is_current"] is False

                # 并发再次发起同一方案同一月份 -> 409 run_already_in_progress
                r_dup = client.post(
                    "/api/v1/tenant/assessments/runs",
                    headers=_auth(admin_tok),
                    json={"scheme_id": scheme_id, "assessment_month": "2026-10"},
                )
                assert r_dup.status_code == 409, r_dup.text
                assert r_dup.json()["code"] == ErrorCode.ASSESSMENT_STATE_CONFLICT.value
                assert r_dup.json()["detail"]["reason"] == "run_already_in_progress"
                assert r_dup.json()["detail"]["existing_batch_id"] == batch1_id

                # DB 级部分唯一索引防线验证
                async def _assert_db_partial_unique_index() -> None:
                    p_eng = create_platform_engine(p_url)
                    p_fac = create_platform_session_factory(p_eng)
                    pool = TenantEnginePool()
                    try:
                        async with (
                            p_fac() as p_s,
                            open_tenant_session(ta.tenant_id, platform_session=p_s, engine_pool=pool) as t_s,
                        ):
                            dup_row = AssessmentRunBatch(
                                id=uuid4(),
                                scheme_id=UUID(scheme_id),
                                assessment_month="2026-10",
                                formula_version_id=ver_oct_id,
                                fetch_config_snapshot=batch1["fetch_config_snapshot"],
                                initiated_by_employee_id=UUID(op_emp_id),
                                task_business_op_id=uuid4(),
                                status=AssessmentRunBatchStatus.QUEUED.value,
                            )
                            t_s.add(dup_row)
                            with pytest.raises(IntegrityError):
                                await t_s.flush()
                            await t_s.rollback()
                    finally:
                        await pool.dispose_all()
                        await p_eng.dispose()

                asyncio.run(_assert_db_partial_unique_index())

                # 6) 经 tenant_outbox -> outbox_relay -> Procrastinate worker 跑完 2026-10 成功闭环
                asyncio.run(
                    _relay_and_drain(
                        p_url,
                        tenant_id=ta.tenant_id,
                        storage_root=storage_root,
                        enc_key=enc_key,
                    )
                )

                r_b1_detail = client.get(f"/api/v1/tenant/assessments/runs/{batch1_id}", headers=_auth(op_tok))
                assert r_b1_detail.status_code == 200, r_b1_detail.text
                b1_done = r_b1_detail.json()
                assert b1_done["status"] == "succeeded", (
                    f"err={b1_done['error_message']} issues={b1_done['validation_issues']}"
                )
                assert b1_done["input_row_count"] == 4
                assert b1_done["input_snapshot_sha256"]
                assert len(b1_done["input_snapshot_sha256"]) == 64
                assert b1_done["input_snapshot_storage_key"].startswith(f"tenants/{ta.tenant_id}/business_attachment/")
                assert b1_done["validation_issues"] == []
                assert b1_done["error_message"] is None
                assert b1_done["progress_current"] == 4
                assert b1_done["progress_total"] == 4
                for stage_key in ("fetching", "validating", "calculating", "total"):
                    assert stage_key in b1_done["stage_timings_ms"]
                    assert b1_done["stage_timings_ms"][stage_key] >= 0

                # 验证落盘 Parquet 文件真实存在且 SHA-256 一致
                disk_snapshot = storage_root / b1_done["input_snapshot_storage_key"]
                assert disk_snapshot.is_file()
                assert compute_file_sha256(disk_snapshot) == b1_done["input_snapshot_sha256"]

                # 验证 task_dispatches 与审计记录
                async def _verify_task_and_audits_after_success() -> None:
                    p_eng = create_platform_engine(p_url)
                    p_fac = create_platform_session_factory(p_eng)
                    pool = TenantEnginePool()
                    try:
                        async with (
                            p_fac() as p_s,
                            open_tenant_session(ta.tenant_id, platform_session=p_s, engine_pool=pool) as t_s,
                        ):
                            td = (
                                await p_s.execute(
                                    select(TaskDispatch).where(
                                        TaskDispatch.business_op_id == UUID(b1_done["task_business_op_id"])
                                    )
                                )
                            ).scalar_one()
                            assert td.kind == ASSESSMENT_RUN_EXECUTE_TASK_NAME
                            assert td.status == "succeeded"
                            assert td.progress_done == 4
                            assert td.progress_total == 4

                            actions = list(
                                (
                                    await t_s.execute(
                                        select(TenantAuditEvent.action).where(TenantAuditEvent.target_id == batch1_id)
                                    )
                                )
                                .scalars()
                                .all()
                            )
                            assert TenantAuditAction.ASSESSMENT_RUN_BATCH_CREATED.value in actions
                            assert TenantAuditAction.ASSESSMENT_RUN_BATCH_SUCCEEDED.value in actions

                            # 模拟 #214 置为当前生效批次，验证后续失败重算绝不触碰它
                            b_row = (
                                await t_s.execute(
                                    select(AssessmentRunBatch).where(AssessmentRunBatch.id == UUID(batch1_id))
                                )
                            ).scalar_one()
                            b_row.is_current = True
                            await t_s.commit()
                    finally:
                        await pool.dispose_all()
                        await p_eng.dispose()

                asyncio.run(_verify_task_and_audits_after_success())

                # 7) 校验失败场景 A：重算 2026-10（含未匹配工号 + 重复工号 + 越界负值）
                # 验证：计算停止、中文问题清单完整、is_current 既有批次不受影响、通知发起人(u1)与方案负责人(admin)
                _exec_biz_sql(
                    platform_admin_url,
                    db_name=biz_db_name,
                    statements=[
                        "DELETE FROM monthly_sales WHERE effective_month = '2026-10'",
                        f"""
                        INSERT INTO monthly_sales VALUES
                        ('2026-10', '{emp1_no}', 'SALES_EAST', -500.0, 100000, 96000, 100000, 0.0),
                        ('2026-10', '{emp1_no}', 'SALES_EAST', 100000, 100000, 96000, 100000, 0.0),
                        ('2026-10', 'UNMATCHED_01', 'SALES_WEST', 95000, 100000, 90000, 100000, 0.0),
                        ('2026-10', 'UNMATCHED_02', 'SALES_WEST', 95000, 100000, 90000, 100000, 0.0)
                        """,
                    ],
                )
                r_fail_launch = client.post(
                    "/api/v1/tenant/assessments/runs",
                    headers=_auth(op_tok),
                    json={"scheme_id": scheme_id, "assessment_month": "2026-10"},
                )
                assert r_fail_launch.status_code == 202, r_fail_launch.text
                fail_batch_id = r_fail_launch.json()["id"]

                asyncio.run(
                    _relay_and_drain(
                        p_url,
                        tenant_id=ta.tenant_id,
                        storage_root=storage_root,
                        enc_key=enc_key,
                    )
                )

                r_fail_detail = client.get(f"/api/v1/tenant/assessments/runs/{fail_batch_id}", headers=_auth(op_tok))
                assert r_fail_detail.status_code == 200, r_fail_detail.text
                fail_detail = r_fail_detail.json()
                assert fail_detail["status"] == "failed"
                assert fail_detail["is_current"] is False
                assert fail_detail["error_message"]
                issue_codes = {i["code"] for i in fail_detail["validation_issues"]}
                assert "below_min_value" in issue_codes
                assert "duplicate_employee_key" in issue_codes
                assert "unmatched_employee_no" in issue_codes
                unmatched_issue = next(
                    i for i in fail_detail["validation_issues"] if i["code"] == "unmatched_employee_no"
                )
                assert unmatched_issue["dimension"] == "employee_match"
                assert unmatched_issue["sample_keys"] == ["UNMATCHED_01", "UNMATCHED_02"]
                assert "UNMATCHED_01" in unmatched_issue["message"]
                assert "UNMATCHED_02" in unmatched_issue["message"]

                # 验证原 is_current=True 批次未被触碰，且发起人(u1)与方案负责人(admin)均收到失败站内通知
                async def _verify_failure_side_effects() -> None:
                    p_eng = create_platform_engine(p_url)
                    p_fac = create_platform_session_factory(p_eng)
                    pool = TenantEnginePool()
                    try:
                        async with (
                            p_fac() as p_s,
                            open_tenant_session(ta.tenant_id, platform_session=p_s, engine_pool=pool) as t_s,
                        ):
                            orig_batch = (
                                await t_s.execute(
                                    select(AssessmentRunBatch).where(AssessmentRunBatch.id == UUID(batch1_id))
                                )
                            ).scalar_one()
                            assert orig_batch.is_current is True
                            assert orig_batch.status == "succeeded"

                            notifs = list(
                                (
                                    await t_s.execute(
                                        select(Notification).where(
                                            Notification.template_code == TemplateCode.ASSESSMENT_RUN_FAILED.value,
                                            Notification.dedupe_key == f"assessment_run_failed:{fail_batch_id}",
                                        )
                                    )
                                )
                                .scalars()
                                .all()
                            )
                            assert len(notifs) == 2
                            recipient_accounts = {n.recipient_account_id for n in notifs}
                            assert recipient_accounts == {op_user.account_id, ta.initial_admin_account_id}
                            for n in notifs:
                                assert n.level == "important"
                                assert n.link_target == LinkTarget.ASSESSMENT_RUNS_DETAIL.value
                                assert n.link_params == {"batch_id": fail_batch_id}

                            td_fail = (
                                await p_s.execute(
                                    select(TaskDispatch).where(
                                        TaskDispatch.business_op_id == UUID(fail_detail["task_business_op_id"])
                                    )
                                )
                            ).scalar_one()
                            assert td_fail.status == "failed"
                            assert td_fail.error_message
                    finally:
                        await pool.dispose_all()
                        await p_eng.dispose()

                asyncio.run(_verify_failure_side_effects())

                # 8) 校验失败场景 B：2026-11 环比人数与总量异常波动（2026-10 有 4 人，2026-11 仅 1 人，波动 75% > 25%）
                # 由方案负责人(admin)自己发起，验证通知按人去重（仅发 1 条）
                _exec_biz_sql(
                    platform_admin_url,
                    db_name=biz_db_name,
                    statements=[
                        f"""
                        INSERT INTO monthly_sales VALUES
                        ('2026-11', '{emp1_no}', 'SALES_EAST', 100000, 100000, 95000, 100000, 0.0)
                        """
                    ],
                )
                r_mom = client.post(
                    "/api/v1/tenant/assessments/runs",
                    headers=_auth(admin_tok),
                    json={"scheme_id": scheme_id, "assessment_month": "2026-11"},
                )
                assert r_mom.status_code == 202, r_mom.text
                mom_batch_id = r_mom.json()["id"]

                asyncio.run(
                    _relay_and_drain(
                        p_url,
                        tenant_id=ta.tenant_id,
                        storage_root=storage_root,
                        enc_key=enc_key,
                    )
                )

                r_mom_detail = client.get(f"/api/v1/tenant/assessments/runs/{mom_batch_id}", headers=_auth(admin_tok))
                assert r_mom_detail.status_code == 200
                mom_detail = r_mom_detail.json()
                assert mom_detail["status"] == "failed"
                mom_codes = {i["code"] for i in mom_detail["validation_issues"]}
                assert "headcount_mom_drift" in mom_codes
                assert "metric_sum_mom_drift" in mom_codes

                # 验证同一人既是发起人又是方案负责人时仅收到 1 条去重通知
                async def _verify_deduped_single_notification() -> None:
                    p_eng = create_platform_engine(p_url)
                    p_fac = create_platform_session_factory(p_eng)
                    pool = TenantEnginePool()
                    try:
                        async with (
                            p_fac() as p_s,
                            open_tenant_session(ta.tenant_id, platform_session=p_s, engine_pool=pool) as t_s,
                        ):
                            notifs = list(
                                (
                                    await t_s.execute(
                                        select(Notification).where(
                                            Notification.dedupe_key == f"assessment_run_failed:{mom_batch_id}"
                                        )
                                    )
                                )
                                .scalars()
                                .all()
                            )
                            assert len(notifs) == 1
                            assert notifs[0].recipient_account_id == ta.initial_admin_account_id
                    finally:
                        await pool.dispose_all()
                        await p_eng.dispose()

                asyncio.run(_verify_deduped_single_notification())

                # 9) 校验失败场景 C：缺少必填列（修改方案取数 SQL 省略 bonus_points）
                r_bad_sql = client.put(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/fetch-config",
                    headers=_auth(admin_tok),
                    json={
                        "expected_version": scheme_ver,
                        "data_source_id": ds_id,
                        "fetch_sql": (
                            "SELECT employee_no, department_code, sales_actual, sales_target, "
                            "collected_amount, billed_amount "
                            "FROM monthly_sales WHERE effective_month = $effective_month"
                        ),
                    },
                )
                assert r_bad_sql.status_code == 200, r_bad_sql.text
                scheme_ver = r_bad_sql.json()["scheme_version"]

                r_miss_col = client.post(
                    "/api/v1/tenant/assessments/runs",
                    headers=_auth(admin_tok),
                    json={"scheme_id": scheme_id, "assessment_month": "2026-12"},
                )
                assert r_miss_col.status_code == 202
                miss_batch_id = r_miss_col.json()["id"]

                _exec_biz_sql(
                    platform_admin_url,
                    db_name=biz_db_name,
                    statements=[
                        f"""
                        INSERT INTO monthly_sales VALUES
                        ('2026-12', '{emp1_no}', 'SALES_EAST', 100000, 100000, 95000, 100000, 0.0)
                        """
                    ],
                )
                asyncio.run(
                    _relay_and_drain(
                        p_url,
                        tenant_id=ta.tenant_id,
                        storage_root=storage_root,
                        enc_key=enc_key,
                    )
                )
                r_miss_detail = client.get(f"/api/v1/tenant/assessments/runs/{miss_batch_id}", headers=_auth(admin_tok))
                assert r_miss_detail.status_code == 200
                miss_issues = r_miss_detail.json()["validation_issues"]
                assert any(
                    i["code"] == "missing_required_column" and i["column"] == "bonus_points" for i in miss_issues
                )

                # 10) 列表筛选与分页查询验证
                r_list_all = client.get(
                    "/api/v1/tenant/assessments/runs",
                    headers=_auth(op_tok),
                    params={"scheme_id": scheme_id},
                )
                assert r_list_all.status_code == 200
                assert r_list_all.json()["total"] == 4

                r_list_failed_oct = client.get(
                    "/api/v1/tenant/assessments/runs",
                    headers=_auth(op_tok),
                    params={"scheme_id": scheme_id, "assessment_month": "2026-10", "status": "failed"},
                )
                assert r_list_failed_oct.status_code == 200
                assert r_list_failed_oct.json()["total"] == 1
                assert r_list_failed_oct.json()["items"][0]["id"] == fail_batch_id

                # 10b) 回归验证：含首尾空白或空白字符串的 employee_no 必须在阶段 2 校验被干净拦截，不得崩溃阶段 3
                r_restore_sql = client.put(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/fetch-config",
                    headers=_auth(admin_tok),
                    json={
                        "expected_version": scheme_ver,
                        "data_source_id": ds_id,
                        "fetch_sql": (
                            "SELECT employee_no, department_code, sales_actual, sales_target, "
                            "collected_amount, billed_amount, bonus_points "
                            "FROM monthly_sales WHERE effective_month = $effective_month "
                            "ORDER BY employee_no ASC"
                        ),
                    },
                )
                assert r_restore_sql.status_code == 200, r_restore_sql.text
                scheme_ver = r_restore_sql.json()["scheme_version"]

                _exec_biz_sql(
                    platform_admin_url,
                    db_name=biz_db_name,
                    statements=[
                        f"""
                        INSERT INTO monthly_sales VALUES
                        ('2027-01', ' {emp1_no} ', 'SALES_EAST', 100000, 100000, 95000, 100000, 0.0),
                        ('2027-01', '   ', 'SALES_EAST', 90000, 100000, 90000, 100000, 0.0)
                        """
                    ],
                )
                r_pad = client.post(
                    "/api/v1/tenant/assessments/runs",
                    headers=_auth(admin_tok),
                    json={"scheme_id": scheme_id, "assessment_month": "2027-01"},
                )
                assert r_pad.status_code == 202, r_pad.text
                pad_batch_id = r_pad.json()["id"]

                asyncio.run(
                    _relay_and_drain(
                        p_url,
                        tenant_id=ta.tenant_id,
                        storage_root=storage_root,
                        enc_key=enc_key,
                    )
                )
                r_pad_detail = client.get(f"/api/v1/tenant/assessments/runs/{pad_batch_id}", headers=_auth(admin_tok))
                assert r_pad_detail.status_code == 200, r_pad_detail.text
                pad_detail = r_pad_detail.json()
                assert pad_detail["status"] == "failed"
                pad_emp_issues = [
                    i
                    for i in pad_detail["validation_issues"]
                    if i["dimension"] == "employee_match" and i["code"] == "unmatched_employee_no"
                ]
                assert len(pad_emp_issues) == 1
                assert set(pad_emp_issues[0]["sample_keys"]) == {f" {emp1_no} ", "   "}
                assert "calculating" not in pad_detail["stage_timings_ms"]

                # 11) 部门范围边界与跨租户隔离
                # 赵磊仅在 finance 域拥有 assessment:run:execute，无权访问归属 east 的方案
                u2_user = sample.accounts["赵磊"]
                u2_emp_id = str(u2_user.employee_ids_by_tenant["A"])
                _create_role_and_assign(
                    client,
                    admin_token=admin_tok,
                    role_code="assessment_runner_finance",
                    role_name="财务部计算专员",
                    permission_codes=[ASSESSMENT_RUN_EXECUTE],
                    data_scope={"type": "department"},
                    employee_id=u2_emp_id,
                    assign_department_id=finance_dept_id,
                )
                u2_tok = _login_tenant(client, username=u2_user.username, tenant_id=ta.tenant_id)
                r_u2_get = client.get(f"/api/v1/tenant/assessments/runs/{batch1_id}", headers=_auth(u2_tok))
                assert r_u2_get.status_code == 404
                assert (
                    client.post(
                        "/api/v1/tenant/assessments/runs",
                        headers=_auth(u2_tok),
                        json={"scheme_id": scheme_id, "assessment_month": "2026-12"},
                    ).status_code
                    == 404
                )
                assert client.get("/api/v1/tenant/assessments/runs", headers=_auth(u2_tok)).json()["total"] == 0

                # 租户 B 管理员访问租户 A 批次与方案 -> 404 & 列表为空
                assert (
                    client.get(f"/api/v1/tenant/assessments/runs/{batch1_id}", headers=_auth(tb_admin_tok)).status_code
                    == 404
                )
                assert (
                    client.post(
                        "/api/v1/tenant/assessments/runs",
                        headers=_auth(tb_admin_tok),
                        json={"scheme_id": scheme_id, "assessment_month": "2026-10"},
                    ).status_code
                    == 404
                )
                assert client.get("/api/v1/tenant/assessments/runs", headers=_auth(tb_admin_tok)).json()["total"] == 0

                # 归档方案后禁止发起计算
                r_arch = client.patch(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}",
                    headers=_auth(admin_tok),
                    json={"expected_version": scheme_ver, "status": "archived"},
                )
                assert r_arch.status_code == 200, r_arch.text
                r_arch_run = client.post(
                    "/api/v1/tenant/assessments/runs",
                    headers=_auth(admin_tok),
                    json={"scheme_id": scheme_id, "assessment_month": "2026-12"},
                )
                assert r_arch_run.status_code == 409
                assert r_arch_run.json()["detail"]["reason"] == "scheme_archived"
        finally:
            asyncio.run(cleanup_golden_sample(sample))
