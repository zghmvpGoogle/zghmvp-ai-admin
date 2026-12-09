"""月度考核结果落库、部门固化、当前生效批次、数据范围与字段策略集成测试（真实 PG 18，#214）。

覆盖：
1. 端到端计算落库、重算原子切换 is_current（旧批次保留且可按 batch_id 查询）、失败重算不触碰原当前生效批次；
2. 部门固化与调岗/改名隔离：员工调岗（sales_1 -> sales_2）且改名后，原部门经理仍能看到调岗前月份结果
   （保留旧姓名与旧部门），新部门经理看不到调岗前月份结果；调岗后新月份计算完成后，新部门经理可见而原部门经理不可见；
3. 五类数据范围（all / department_and_below / department / custom_departments / self）+ 同域拒绝优先 + 无权限 403；
   其中“仅本人”范围按主人拍板 2（本期不做员工本人查看）看不到任何结果，下钻 404；
4. 逐域字段策略（同页 sales_1 明文 + sales_2 脱敏、无策略隐藏）+ 明文查看写数据访问审计 + keyword 不匹配手机号防侧信道；
5. 仅持 assessment:result:read 权限的管理者可通过 /results/options 获取联动方案、月份、历史批次与固化部门选项；
6. 筛选（方案、月份、历史批次、固化部门、关键字、分数区间含 422）、排序与分页；
7. 跨租户隔离：租户 B 管理员传入租户 A 的 scheme_id / batch_id / department_id 返回空且零信息泄露。
"""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from app.auth.field_policy import FIELD_EMPLOYEE_PHONE, FieldPolicyLevel
from app.auth.guard import get_clock
from app.auth.permissions import ASSESSMENT_RESULT_READ
from app.auth.tenant_audit import TenantAuditAction
from app.core.errors import ErrorCode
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
from app.db.tenant.audit import TenantAuditEvent
from app.db.tenant.employees import Employee, EmployeeType
from app.db.tenant.rbac import EmployeeDenyRule, TenantDataScopeType, TenantDenyRuleType
from app.engine.formulas import FormulaDefinition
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


@contextmanager
def _temporary_biz_pg(
    admin_url_raw: str,
    *,
    db_name: str,
) -> Generator[tuple[str, int, str, str, str]]:
    admin_url = make_url(admin_url_raw)
    host = admin_url.host or "127.0.0.1"
    port = int(admin_url.port or 5432)
    ro_user = f"res_ro_{uuid4().hex[:10]}"
    ro_password = f"ResRoPass#{uuid4().hex[:12]}"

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
                            billed_amount DOUBLE PRECISION NOT NULL
                        )
                        """
                    )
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


def _exec_biz_sql(admin_url_raw: str, *, db_name: str, statements: list[str]) -> None:
    biz_engine = create_engine(
        make_url(admin_url_raw).set(database=db_name),
        isolation_level="AUTOCOMMIT",
        poolclass=NullPool,
    )
    try:
        with biz_engine.connect() as conn:
            for sql in statements:
                conn.execute(text(sql))
    finally:
        biz_engine.dispose()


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


def _create_role_and_assign(
    client: TestClient,
    *,
    admin_headers: dict[str, str],
    code: str,
    name: str,
    permission_codes: list[str],
    scope_type: TenantDataScopeType,
    scope_department_ids: list[str],
    field_policies: list[dict[str, str]],
    employee_id: UUID,
    assign_department_id: UUID,
) -> str:
    r_role = client.post(
        "/api/v1/tenant/roles",
        headers=admin_headers,
        json={
            "code": code,
            "name": name,
            "permission_codes": permission_codes,
            "data_scope": {"type": scope_type.value, "department_ids": scope_department_ids},
            "field_policies": field_policies,
        },
    )
    assert r_role.status_code == 201, r_role.text
    role_id = str(r_role.json()["role_id"])

    r_assign = client.post(
        "/api/v1/tenant/roles/assignments",
        headers=admin_headers,
        json={"employee_id": str(employee_id), "role_id": role_id, "department_id": str(assign_department_id)},
    )
    assert r_assign.status_code == 201, r_assign.text
    return role_id


def test_assessment_results_end_to_end_transfer_isolation_scopes_and_field_policies(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """全链路验证落库、原子切换、失败保留、调岗隔离、五类数据范围、逐域字段策略、筛选排序分页与跨租户隔离。"""
    now = datetime.now(UTC)
    enc_key = generate_encryption_key()
    storage_root = tmp_path / "storage"
    storage_root.mkdir(parents=True, exist_ok=True)
    biz_db_name = f"res_biz_{uuid4().hex[:8]}"
    formula = FormulaDefinition.model_validate_json((GOLDEN_OCT_DIR / "formula.json").read_text(encoding="utf-8"))

    with (
        _temporary_biz_pg(platform_admin_url, db_name=biz_db_name) as (pg_host, pg_port, pg_db, pg_user, pg_pass),
        temporary_platform_database(platform_admin_url) as (_p_db, p_url),
    ):
        sample = asyncio.run(build_golden_sample(p_url))
        try:
            ta = sample.tenants["A"]
            tb = sample.tenants["B"]

            root_dept = ta.departments["root"]
            east_dept = ta.departments["east"]
            sales_1_dept = ta.departments["sales_1"]
            sales_2_dept = ta.departments["sales_2"]
            finance_dept = ta.departments["finance"]

            # 创建 4 名测试参评员工：E101(sales_1，稍后调岗至 sales_2 并改名)、E102(sales_1)、
            # E201(sales_2)、E301(finance)，以及独立管理者账号（均不持有 run/scheme 权限）
            from app.core.security import hash_password

            pw_hash = hash_password(GOLDEN_ACCOUNT_PASSWORD)

            async def _seed_employees() -> dict[str, tuple[UUID, UUID, str]]:
                p_eng = create_platform_engine(p_url)
                p_fac = create_platform_session_factory(p_eng)
                pool = TenantEnginePool()
                specs = [
                    ("e101", "E101", "王旧名", sales_1_dept, "13800130101"),
                    ("e102", "E102", "李销售", sales_1_dept, "13800130102"),
                    ("e201", "E201", "赵华南", sales_2_dept, "13800130201"),
                    ("e301", "E301", "周财务", finance_dept, "13800130301"),
                    ("mgr_s1", "MGR_S1", "一部经理", sales_1_dept, "13900001001"),
                    ("mgr_s2", "MGR_S2", "二部经理", sales_2_dept, "13900001002"),
                    ("mgr_east", "MGR_EAST", "华东总监", east_dept, "13900001003"),
                    ("mgr_custom", "MGR_CUST", "跨部专员", root_dept, "13900001004"),
                    ("mgr_deny", "MGR_DENY", "被拒经理", east_dept, "13900001005"),
                    ("no_perm", "NO_PERM", "无权成员", sales_1_dept, "13900001006"),
                ]
                created: dict[str, tuple[UUID, UUID, str]] = {}
                try:
                    async with p_fac() as p_s:
                        acc_map: dict[str, tuple[UUID, str]] = {}
                        for key, _emp_no, name, _dept, _phone in specs:
                            acc_id = uuid4()
                            uname = f"res_{key}_{uuid4().hex[:5]}"
                            p_s.add(
                                PlatformAccount(
                                    id=acc_id,
                                    username=uname,
                                    display_name=name,
                                    email=f"{uname}@example.com",
                                    password_hash=pw_hash,
                                    password_change_required=False,
                                )
                            )
                            p_s.add(
                                TenantMembership(
                                    tenant_id=ta.tenant_id,
                                    account_id=acc_id,
                                    status=TenantMembershipStatus.ACTIVE,
                                )
                            )
                            acc_map[key] = (acc_id, uname)
                        await p_s.commit()

                    async with (
                        p_fac() as p_s2,
                        open_tenant_session(ta.tenant_id, platform_session=p_s2, engine_pool=pool) as t_s,
                    ):
                        for key, emp_no, name, dept_id, phone in specs:
                            acc_id, uname = acc_map[key]
                            emp_id = uuid4()
                            t_s.add(
                                Employee(
                                    id=emp_id,
                                    account_id=acc_id,
                                    employee_type=EmployeeType.MEMBER.value,
                                    employee_no=emp_no,
                                    display_name=name,
                                    primary_department_id=dept_id,
                                    phone=phone,
                                )
                            )
                            created[key] = (emp_id, acc_id, uname)
                        await t_s.commit()
                finally:
                    await pool.dispose_all()
                    await p_eng.dispose()
                return created

            seeded = asyncio.run(_seed_employees())

            # 写入 2026-10 业务数据（4 名参评员工）
            _exec_biz_sql(
                platform_admin_url,
                db_name=biz_db_name,
                statements=[
                    """
                    INSERT INTO monthly_sales VALUES
                    ('2026-10', 'E101', 'S1', 125000, 100000, 5.0,  96000, 100000),
                    ('2026-10', 'E102', 'S1', 90000,  100000, 0.0,  95000, 100000),
                    ('2026-10', 'E201', 'S2', 145000, 100000, 10.0, 90000, 100000),
                    ('2026-10', 'E301', 'FIN', 60000, 100000, -5.0, 75000, 100000)
                    """
                ],
            )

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
                admin_tok = _login_tenant(client, username=ta.initial_admin_username, tenant_id=ta.tenant_id)
                tb_admin_tok = _login_tenant(client, username=tb.initial_admin_username, tenant_id=tb.tenant_id)
                admin_headers = _auth(admin_tok)

                # 校验菜单包含「考核结果」
                r_me = client.get("/api/v1/session/me", headers=admin_headers)
                assert r_me.status_code == 200
                assert any(
                    m["key"] == "tenant.assessment.results" and m["path"] == "/assessment/results"
                    for m in r_me.json()["menus"]
                )

                # 配置数据源、方案、取数配置与已发布公式（2026-10）
                r_ds = client.post(
                    "/api/v1/tenant/data-sources",
                    headers=admin_headers,
                    json={
                        "code": "res_dw",
                        "name": "结果测试业务库",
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

                r_scheme = client.post(
                    "/api/v1/tenant/assessments/schemes",
                    headers=admin_headers,
                    json={
                        "code": "sales_res_test",
                        "name": "销售综合月度考核",
                        "department_id": str(root_dept),
                        "default_data_source_id": ds_id,
                    },
                )
                assert r_scheme.status_code == 201, r_scheme.text
                scheme_id = r_scheme.json()["id"]

                r_fc = client.put(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/fetch-config",
                    headers=admin_headers,
                    json={
                        "expected_version": 1,
                        "data_source_id": ds_id,
                        "fetch_sql": (
                            "SELECT employee_no, department_code, sales_actual, sales_target, "
                            "bonus_points, collected_amount, billed_amount "
                            "FROM monthly_sales WHERE effective_month = $effective_month ORDER BY employee_no ASC"
                        ),
                    },
                )
                assert r_fc.status_code == 200, r_fc.text

                r_ver = client.post(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/versions",
                    headers=admin_headers,
                    json={
                        "effective_month": "2026-10",
                        "formula_definition": formula.model_dump(mode="json"),
                    },
                )
                assert r_ver.status_code == 201, r_ver.text
                ver_id = UUID(r_ver.json()["id"])

                async def _publish_formula() -> None:
                    p_eng = create_platform_engine(p_url)
                    p_fac = create_platform_session_factory(p_eng)
                    pool = TenantEnginePool()
                    try:
                        async with (
                            p_fac() as p_s,
                            open_tenant_session(ta.tenant_id, platform_session=p_s, engine_pool=pool) as t_s,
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

                asyncio.run(_publish_formula())

                # === 1) 首次发起 2026-10 计算（Batch 1）并落库 ===
                r_b1 = client.post(
                    "/api/v1/tenant/assessments/runs",
                    headers=admin_headers,
                    json={"scheme_id": scheme_id, "assessment_month": "2026-10"},
                )
                assert r_b1.status_code == 202, r_b1.text
                batch1_id = r_b1.json()["id"]
                asyncio.run(_relay_and_drain(p_url, tenant_id=ta.tenant_id, storage_root=storage_root, enc_key=enc_key))

                # 验证 Batch 1 成为当前生效批次，且 4 条结果落库（E101=109, E201=106, E102=88, E301=52）
                r_q1 = client.get(
                    "/api/v1/tenant/assessments/results",
                    headers=admin_headers,
                    params={"scheme_id": scheme_id, "assessment_month": "2026-10"},
                )
                assert r_q1.status_code == 200, r_q1.text
                q1_body = r_q1.json()
                assert q1_body["total"] == 4
                assert q1_body["active_batch"]["id"] == batch1_id
                assert q1_body["active_batch"]["is_current"] is True
                assert [(i["employee_no"], i["total_score"], i["rank"]) for i in q1_body["items"]] == [
                    ("E101", 109.0, 1),
                    ("E201", 106.0, 2),
                    ("E102", 88.0, 3),
                    ("E301", 52.0, 4),
                ]

                # === 2) 修正业务库数据并重算 2026-10（Batch 2）：原子切换 is_current，Batch 1 保留且可查 ===
                _exec_biz_sql(
                    platform_admin_url,
                    db_name=biz_db_name,
                    statements=[
                        "UPDATE monthly_sales SET sales_actual = 100000, bonus_points = 0.0 "
                        "WHERE effective_month = '2026-10' AND employee_no = 'E101'"
                    ],
                )
                r_b2 = client.post(
                    "/api/v1/tenant/assessments/runs",
                    headers=admin_headers,
                    json={"scheme_id": scheme_id, "assessment_month": "2026-10"},
                )
                assert r_b2.status_code == 202, r_b2.text
                batch2_id = r_b2.json()["id"]
                asyncio.run(_relay_and_drain(p_url, tenant_id=ta.tenant_id, storage_root=storage_root, enc_key=enc_key))

                # 默认查询命中新当前生效批次 Batch 2（E101 降至 100.0，E201 升至第 1 名 106.0）
                r_q2 = client.get(
                    "/api/v1/tenant/assessments/results",
                    headers=admin_headers,
                    params={"scheme_id": scheme_id, "assessment_month": "2026-10"},
                )
                assert r_q2.status_code == 200, r_q2.text
                q2_body = r_q2.json()
                assert q2_body["active_batch"]["id"] == batch2_id
                assert q2_body["active_batch"]["is_current"] is True
                assert [(i["employee_no"], i["total_score"], i["rank"]) for i in q2_body["items"]] == [
                    ("E201", 106.0, 1),
                    ("E101", 100.0, 2),
                    ("E102", 88.0, 3),
                    ("E301", 52.0, 4),
                ]

                # 指定 batch_id=batch1_id 仍可完整查看历史批次 Batch 1（is_current=False，E101 仍为 109.0）
                r_hist = client.get(
                    "/api/v1/tenant/assessments/results",
                    headers=admin_headers,
                    params={"scheme_id": scheme_id, "assessment_month": "2026-10", "batch_id": batch1_id},
                )
                assert r_hist.status_code == 200, r_hist.text
                hist_body = r_hist.json()
                assert hist_body["active_batch"]["id"] == batch1_id
                assert hist_body["active_batch"]["is_current"] is False
                assert [(i["employee_no"], i["total_score"], i["rank"]) for i in hist_body["items"]] == [
                    ("E101", 109.0, 1),
                    ("E201", 106.0, 2),
                    ("E102", 88.0, 3),
                    ("E301", 52.0, 4),
                ]

                # === 3) 失败重算（写入未知工号 E999）：Batch 3 失败，原当前生效批次 Batch 2 与结果完全不受影响 ===
                _exec_biz_sql(
                    platform_admin_url,
                    db_name=biz_db_name,
                    statements=[
                        "INSERT INTO monthly_sales VALUES ('2026-10', 'E999', 'S1', 100000, 100000, 0.0, 95000, 100000)"
                    ],
                )
                r_b3 = client.post(
                    "/api/v1/tenant/assessments/runs",
                    headers=admin_headers,
                    json={"scheme_id": scheme_id, "assessment_month": "2026-10"},
                )
                assert r_b3.status_code == 202, r_b3.text
                batch3_id = UUID(r_b3.json()["id"])
                asyncio.run(_relay_and_drain(p_url, tenant_id=ta.tenant_id, storage_root=storage_root, enc_key=enc_key))

                async def _assert_batch3_failed_and_batch2_intact() -> None:
                    p_eng = create_platform_engine(p_url)
                    p_fac = create_platform_session_factory(p_eng)
                    pool = TenantEnginePool()
                    try:
                        async with (
                            p_fac() as p_s,
                            open_tenant_session(ta.tenant_id, platform_session=p_s, engine_pool=pool) as t_s,
                        ):
                            b3 = (
                                await t_s.execute(select(AssessmentRunBatch).where(AssessmentRunBatch.id == batch3_id))
                            ).scalar_one()
                            assert b3.status == AssessmentRunBatchStatus.FAILED.value
                            assert b3.is_current is False
                            b3_rows = (
                                (
                                    await t_s.execute(
                                        select(AssessmentResult).where(AssessmentResult.batch_id == batch3_id)
                                    )
                                )
                                .scalars()
                                .all()
                            )
                            assert b3_rows == []
                            b2 = (
                                await t_s.execute(
                                    select(AssessmentRunBatch).where(AssessmentRunBatch.id == UUID(batch2_id))
                                )
                            ).scalar_one()
                            assert b2.is_current is True
                    finally:
                        await pool.dispose_all()
                        await p_eng.dispose()

                asyncio.run(_assert_batch3_failed_and_batch2_intact())
                _exec_biz_sql(
                    platform_admin_url,
                    db_name=biz_db_name,
                    statements=["DELETE FROM monthly_sales WHERE employee_no = 'E999'"],
                )

                # === 4) 调岗 + 改名隔离测试（主人拍板 A） ===
                # 先为一部经理（仅 sales_1 部门域，仅持 assessment:result:read，无手机字段权限 -> hide）与
                # 二部经理（仅 sales_2 部门域，仅持 assessment:result:read，手机号 mask）分配角色
                _create_role_and_assign(
                    client,
                    admin_headers=admin_headers,
                    code="res_dept_hide",
                    name="部门结果查看(隐藏手机)",
                    permission_codes=[ASSESSMENT_RESULT_READ],
                    scope_type=TenantDataScopeType.DEPARTMENT,
                    scope_department_ids=[],
                    field_policies=[],
                    employee_id=seeded["mgr_s1"][0],
                    assign_department_id=sales_1_dept,
                )
                _create_role_and_assign(
                    client,
                    admin_headers=admin_headers,
                    code="res_dept_mask",
                    name="部门结果查看(脱敏手机)",
                    permission_codes=[ASSESSMENT_RESULT_READ],
                    scope_type=TenantDataScopeType.DEPARTMENT,
                    scope_department_ids=[],
                    field_policies=[{"field_key": FIELD_EMPLOYEE_PHONE, "level": FieldPolicyLevel.MASK.value}],
                    employee_id=seeded["mgr_s2"][0],
                    assign_department_id=sales_2_dept,
                )

                # 员工 E101 从 sales_1 调岗至 sales_2，并将姓名改为「王新名」
                async def _transfer_and_rename_e101() -> None:
                    p_eng = create_platform_engine(p_url)
                    p_fac = create_platform_session_factory(p_eng)
                    pool = TenantEnginePool()
                    try:
                        async with (
                            p_fac() as p_s,
                            open_tenant_session(ta.tenant_id, platform_session=p_s, engine_pool=pool) as t_s,
                        ):
                            e101 = (
                                await t_s.execute(select(Employee).where(Employee.id == seeded["e101"][0]))
                            ).scalar_one()
                            e101.primary_department_id = sales_2_dept
                            e101.display_name = "王新名"
                            await t_s.commit()
                    finally:
                        await pool.dispose_all()
                        await p_eng.dispose()

                asyncio.run(_transfer_and_rename_e101())

                mgr_s1_tok = _login_tenant(client, username=seeded["mgr_s1"][2], tenant_id=ta.tenant_id)
                mgr_s2_tok = _login_tenant(client, username=seeded["mgr_s2"][2], tenant_id=ta.tenant_id)

                # 调岗后查 2026-10：原部门经理(mgr_s1)仍看到 E101（固化姓名「王旧名」、固化部门 sales_1）且手机号 hide
                r_s1_oct = client.get(
                    "/api/v1/tenant/assessments/results",
                    headers=_auth(mgr_s1_tok),
                    params={"scheme_id": scheme_id, "assessment_month": "2026-10"},
                )
                assert r_s1_oct.status_code == 200, r_s1_oct.text
                s1_oct_items = r_s1_oct.json()["items"]
                assert [i["employee_no"] for i in s1_oct_items] == ["E101", "E102"]
                assert s1_oct_items[0]["employee_name"] == "王旧名"
                assert s1_oct_items[0]["department_id"] == str(sales_1_dept)
                assert s1_oct_items[0]["employee_phone"] is None
                assert s1_oct_items[0]["employee_phone_level"] == "hide"

                # 调岗后查 2026-10：新部门经理(mgr_s2)看不到 E101，只看到 E201（手机号 mask）
                r_s2_oct = client.get(
                    "/api/v1/tenant/assessments/results",
                    headers=_auth(mgr_s2_tok),
                    params={"scheme_id": scheme_id, "assessment_month": "2026-10"},
                )
                assert r_s2_oct.status_code == 200, r_s2_oct.text
                s2_oct_items = r_s2_oct.json()["items"]
                assert [i["employee_no"] for i in s2_oct_items] == ["E201"]
                assert s2_oct_items[0]["employee_phone"] == "138****0201"
                assert s2_oct_items[0]["employee_phone_level"] == "mask"

                # 新部门经理试图通过 department_id=sales_1 或 keyword=E101 越权查 2026-10 -> 0 条
                r_s2_probe = client.get(
                    "/api/v1/tenant/assessments/results",
                    headers=_auth(mgr_s2_tok),
                    params={
                        "scheme_id": scheme_id,
                        "assessment_month": "2026-10",
                        "department_id": str(sales_1_dept),
                    },
                )
                assert r_s2_probe.status_code == 200
                assert r_s2_probe.json()["total"] == 0

                # 计算 2026-11（此时 E101 主部门已为 sales_2，姓名为「王新名」）
                _exec_biz_sql(
                    platform_admin_url,
                    db_name=biz_db_name,
                    statements=[
                        """
                        INSERT INTO monthly_sales VALUES
                        ('2026-11', 'E101', 'S2', 130000, 100000, 0.0, 96000, 100000),
                        ('2026-11', 'E102', 'S1', 95000,  100000, 0.0, 95000, 100000),
                        ('2026-11', 'E201', 'S2', 120000, 100000, 0.0, 90000, 100000),
                        ('2026-11', 'E301', 'FIN', 70000, 100000, 0.0, 80000, 100000)
                        """
                    ],
                )
                r_nov = client.post(
                    "/api/v1/tenant/assessments/runs",
                    headers=admin_headers,
                    json={"scheme_id": scheme_id, "assessment_month": "2026-11"},
                )
                assert r_nov.status_code == 202, r_nov.text
                asyncio.run(_relay_and_drain(p_url, tenant_id=ta.tenant_id, storage_root=storage_root, enc_key=enc_key))

                # 2026-11：新部门经理(mgr_s2)看到 E101（「王新名」、sales_2）与 E201，原部门经理(mgr_s1)只看到 E102
                r_s2_nov = client.get(
                    "/api/v1/tenant/assessments/results",
                    headers=_auth(mgr_s2_tok),
                    params={"scheme_id": scheme_id, "assessment_month": "2026-11"},
                )
                assert r_s2_nov.status_code == 200, r_s2_nov.text
                s2_nov_items = r_s2_nov.json()["items"]
                assert {i["employee_no"] for i in s2_nov_items} == {"E101", "E201"}
                e101_nov = next(i for i in s2_nov_items if i["employee_no"] == "E101")
                assert e101_nov["employee_name"] == "王新名"
                assert e101_nov["department_id"] == str(sales_2_dept)

                r_s1_nov = client.get(
                    "/api/v1/tenant/assessments/results",
                    headers=_auth(mgr_s1_tok),
                    params={"scheme_id": scheme_id, "assessment_month": "2026-11"},
                )
                assert r_s1_nov.status_code == 200
                assert [i["employee_no"] for i in r_s1_nov.json()["items"]] == ["E102"]

                # === 5) 验证 /results/options 对仅持 assessment:result:read 的管理者可用 ===
                r_opt_s1 = client.get(
                    "/api/v1/tenant/assessments/results/options",
                    headers=_auth(mgr_s1_tok),
                    params={"scheme_id": scheme_id, "assessment_month": "2026-10"},
                )
                assert r_opt_s1.status_code == 200, r_opt_s1.text
                opt_s1 = r_opt_s1.json()
                assert [s["id"] for s in opt_s1["schemes"]] == [scheme_id]
                assert opt_s1["months"] == ["2026-11", "2026-10"]
                # 2026-10 有 2 个成功批次（Batch 2 current + Batch 1 历史），且可见人数均为 2（sales_1）
                assert len(opt_s1["batches"]) == 2
                assert opt_s1["batches"][0]["id"] == batch2_id
                assert opt_s1["batches"][0]["is_current"] is True
                assert opt_s1["batches"][0]["visible_row_count"] == 2
                assert opt_s1["batches"][1]["id"] == batch1_id
                assert opt_s1["batches"][1]["is_current"] is False
                # 仅返回数据范围内可见的固化部门 sales_1
                assert [d["department_id"] for d in opt_s1["departments"]] == [str(sales_1_dept)]

                # === 6) 验证其余数据范围（department_and_below / custom / self / deny / 403）与逐域字段策略 ===
                # 华东总监：sales_1 持 plain、east(含下级) 持 mask -> 同页 sales_1 明文、sales_2 脱敏，不含 finance
                _create_role_and_assign(
                    client,
                    admin_headers=admin_headers,
                    code="res_east_sub_mask",
                    name="华东下级脱敏",
                    permission_codes=[ASSESSMENT_RESULT_READ],
                    scope_type=TenantDataScopeType.DEPARTMENT_AND_BELOW,
                    scope_department_ids=[],
                    field_policies=[{"field_key": FIELD_EMPLOYEE_PHONE, "level": FieldPolicyLevel.MASK.value}],
                    employee_id=seeded["mgr_east"][0],
                    assign_department_id=east_dept,
                )
                _create_role_and_assign(
                    client,
                    admin_headers=admin_headers,
                    code="res_s1_plain",
                    name="一部明文",
                    permission_codes=[ASSESSMENT_RESULT_READ],
                    scope_type=TenantDataScopeType.DEPARTMENT,
                    scope_department_ids=[],
                    field_policies=[{"field_key": FIELD_EMPLOYEE_PHONE, "level": FieldPolicyLevel.PLAIN.value}],
                    employee_id=seeded["mgr_east"][0],
                    assign_department_id=sales_1_dept,
                )
                # 自定义部门范围（sales_1 + finance）
                _create_role_and_assign(
                    client,
                    admin_headers=admin_headers,
                    code="res_custom_s1_fin",
                    name="自定义一部加财务",
                    permission_codes=[ASSESSMENT_RESULT_READ],
                    scope_type=TenantDataScopeType.CUSTOM_DEPARTMENTS,
                    scope_department_ids=[str(sales_1_dept), str(finance_dept)],
                    field_policies=[],
                    employee_id=seeded["mgr_custom"][0],
                    assign_department_id=root_dept,
                )
                # 仅本人范围（self）：授予 E102
                _create_role_and_assign(
                    client,
                    admin_headers=admin_headers,
                    code="res_self_only",
                    name="仅本人结果",
                    permission_codes=[ASSESSMENT_RESULT_READ],
                    scope_type=TenantDataScopeType.SELF,
                    scope_department_ids=[],
                    field_policies=[],
                    employee_id=seeded["e102"][0],
                    assign_department_id=sales_1_dept,
                )
                # 华东下级但显式拒绝 sales_2 域
                _create_role_and_assign(
                    client,
                    admin_headers=admin_headers,
                    code="res_east_for_deny",
                    name="华东待拒",
                    permission_codes=[ASSESSMENT_RESULT_READ],
                    scope_type=TenantDataScopeType.DEPARTMENT_AND_BELOW,
                    scope_department_ids=[],
                    field_policies=[],
                    employee_id=seeded["mgr_deny"][0],
                    assign_department_id=east_dept,
                )

                async def _add_deny_rule_on_sales2() -> None:
                    p_eng = create_platform_engine(p_url)
                    p_fac = create_platform_session_factory(p_eng)
                    pool = TenantEnginePool()
                    try:
                        async with (
                            p_fac() as p_s,
                            open_tenant_session(ta.tenant_id, platform_session=p_s, engine_pool=pool) as t_s,
                        ):
                            t_s.add(
                                EmployeeDenyRule(
                                    id=uuid4(),
                                    employee_id=seeded["mgr_deny"][0],
                                    department_id=sales_2_dept,
                                    rule_type=TenantDenyRuleType.PERMISSION.value,
                                    permission_code=ASSESSMENT_RESULT_READ,
                                    created_by_employee_id=seeded["mgr_s1"][0],
                                )
                            )
                            from app.db.tenant.rbac import PolicyVersion

                            pv = (
                                await t_s.execute(select(PolicyVersion).where(PolicyVersion.id == 1).with_for_update())
                            ).scalar_one()
                            pv.version += 1
                            await t_s.commit()
                    finally:
                        await pool.dispose_all()
                        await p_eng.dispose()

                asyncio.run(_add_deny_rule_on_sales2())

                mgr_east_tok = _login_tenant(client, username=seeded["mgr_east"][2], tenant_id=ta.tenant_id)
                mgr_custom_tok = _login_tenant(client, username=seeded["mgr_custom"][2], tenant_id=ta.tenant_id)
                e102_tok = _login_tenant(client, username=seeded["e102"][2], tenant_id=ta.tenant_id)
                mgr_deny_tok = _login_tenant(client, username=seeded["mgr_deny"][2], tenant_id=ta.tenant_id)
                no_perm_tok = _login_tenant(client, username=seeded["no_perm"][2], tenant_id=ta.tenant_id)

                # 6a) 华东总监：看 sales_1 + sales_2（不含 finance），同页明文/脱敏并存且写敏感查看审计
                r_east = client.get(
                    "/api/v1/tenant/assessments/results",
                    headers=_auth(mgr_east_tok),
                    params={"scheme_id": scheme_id, "assessment_month": "2026-10"},
                )
                assert r_east.status_code == 200, r_east.text
                east_by_no = {i["employee_no"]: i for i in r_east.json()["items"]}
                assert set(east_by_no) == {"E101", "E102", "E201"}
                assert east_by_no["E101"]["employee_phone"] == "13800130101"
                assert east_by_no["E101"]["employee_phone_level"] == "plain"
                assert east_by_no["E102"]["employee_phone"] == "13800130102"
                assert east_by_no["E102"]["employee_phone_level"] == "plain"
                assert east_by_no["E201"]["employee_phone"] == "138****0201"
                assert east_by_no["E201"]["employee_phone_level"] == "mask"

                # 确认数据访问审计已落库（针对 mgr_east 明文查看，不包含 mgr_s2 脱敏查看）
                async def _count_sensitive_audits(emp_id: UUID) -> int:
                    p_eng = create_platform_engine(p_url)
                    p_fac = create_platform_session_factory(p_eng)
                    pool = TenantEnginePool()
                    try:
                        async with (
                            p_fac() as p_s,
                            open_tenant_session(ta.tenant_id, platform_session=p_s, engine_pool=pool) as t_s,
                        ):
                            rows = (
                                (
                                    await t_s.execute(
                                        select(TenantAuditEvent).where(
                                            TenantAuditEvent.action
                                            == TenantAuditAction.EMPLOYEE_SENSITIVE_VIEWED.value,
                                            TenantAuditEvent.actor_employee_id == emp_id,
                                        )
                                    )
                                )
                                .scalars()
                                .all()
                            )
                            return len(rows)
                    finally:
                        await pool.dispose_all()
                        await p_eng.dispose()

                assert asyncio.run(_count_sensitive_audits(seeded["mgr_east"][0])) >= 1
                assert asyncio.run(_count_sensitive_audits(seeded["mgr_s2"][0])) == 0

                # 6b) 自定义范围：仅 sales_1 + finance（E101, E102, E301），不含 sales_2（E201）
                r_custom = client.get(
                    "/api/v1/tenant/assessments/results",
                    headers=_auth(mgr_custom_tok),
                    params={"scheme_id": scheme_id, "assessment_month": "2026-10"},
                )
                assert r_custom.status_code == 200
                assert {i["employee_no"] for i in r_custom.json()["items"]} == {"E101", "E102", "E301"}

                # 6c) 仅本人（self）：主人拍板本期不做员工本人查看结果，“仅本人”范围看不到任何结果（含本人）
                r_self = client.get(
                    "/api/v1/tenant/assessments/results",
                    headers=_auth(e102_tok),
                    params={"scheme_id": scheme_id, "assessment_month": "2026-10"},
                )
                assert r_self.status_code == 200
                assert r_self.json()["items"] == []
                assert r_self.json()["total"] == 0
                r_self_detail = client.get(
                    f"/api/v1/tenant/assessments/results/{east_by_no['E102']['id']}",
                    headers=_auth(e102_tok),
                )
                assert r_self_detail.status_code == 404, r_self_detail.text
                r_self_options = client.get(
                    "/api/v1/tenant/assessments/results/options",
                    headers=_auth(e102_tok),
                )
                assert r_self_options.status_code == 200
                assert r_self_options.json()["schemes"] == []

                # 6d) 拒绝优先：mgr_deny 在 sales_2 被拒 -> 只看 sales_1（E101, E102），不含 E201
                r_deny = client.get(
                    "/api/v1/tenant/assessments/results",
                    headers=_auth(mgr_deny_tok),
                    params={"scheme_id": scheme_id, "assessment_month": "2026-10"},
                )
                assert r_deny.status_code == 200
                assert {i["employee_no"] for i in r_deny.json()["items"]} == {"E101", "E102"}

                # 6e) 无权限账号调用 /results 与 /results/options -> 403 PERMISSION_DENIED
                for path in ("/api/v1/tenant/assessments/results", "/api/v1/tenant/assessments/results/options"):
                    r_no = client.get(path, headers=_auth(no_perm_tok))
                    assert r_no.status_code == 403
                    assert r_no.json()["code"] == ErrorCode.PERMISSION_DENIED

                # === 7) 筛选、排序、分页与防手机号侧信道 ===
                # 关键字按工号与固化姓名检索
                r_kw_name = client.get(
                    "/api/v1/tenant/assessments/results",
                    headers=admin_headers,
                    params={"scheme_id": scheme_id, "assessment_month": "2026-10", "keyword": "王旧"},
                )
                assert r_kw_name.status_code == 200
                assert [i["employee_no"] for i in r_kw_name.json()["items"]] == ["E101"]

                # 关键字绝不匹配手机号（防 hide/mask 侧信道探测）
                r_kw_phone = client.get(
                    "/api/v1/tenant/assessments/results",
                    headers=admin_headers,
                    params={"scheme_id": scheme_id, "assessment_month": "2026-10", "keyword": "13800130101"},
                )
                assert r_kw_phone.status_code == 200
                assert r_kw_phone.json()["total"] == 0

                # 分数区间筛选 + 合法排序 + 分页
                r_range = client.get(
                    "/api/v1/tenant/assessments/results",
                    headers=admin_headers,
                    params={
                        "scheme_id": scheme_id,
                        "assessment_month": "2026-10",
                        "min_score": 80,
                        "max_score": 105,
                        "sort_by": "total_score",
                        "sort_order": "asc",
                    },
                )
                assert r_range.status_code == 200
                assert [(i["employee_no"], i["total_score"]) for i in r_range.json()["items"]] == [
                    ("E102", 88.0),
                    ("E101", 100.0),
                ]

                # 非法分数区间（min_score > max_score）-> 422 VALIDATION_FAILED
                r_bad_range = client.get(
                    "/api/v1/tenant/assessments/results",
                    headers=admin_headers,
                    params={"min_score": 100, "max_score": 50},
                )
                assert r_bad_range.status_code == 422
                assert r_bad_range.json()["code"] == ErrorCode.VALIDATION_FAILED

                # 分页 + employee_no 倒序
                r_page2 = client.get(
                    "/api/v1/tenant/assessments/results",
                    headers=admin_headers,
                    params={
                        "scheme_id": scheme_id,
                        "assessment_month": "2026-10",
                        "sort_by": "employee_no",
                        "sort_order": "desc",
                        "page": 2,
                        "page_size": 2,
                    },
                )
                assert r_page2.status_code == 200
                assert r_page2.json()["total"] == 4
                assert [i["employee_no"] for i in r_page2.json()["items"]] == ["E102", "E101"]

                # === 8) 跨租户隔离：租户 B 传入租户 A 的 scheme_id / batch_id / department_id 返回空且零泄露 ===
                r_tb_res = client.get(
                    "/api/v1/tenant/assessments/results",
                    headers=_auth(tb_admin_tok),
                    params={"scheme_id": scheme_id, "batch_id": batch2_id, "department_id": str(sales_1_dept)},
                )
                assert r_tb_res.status_code == 200
                assert r_tb_res.json()["total"] == 0
                assert r_tb_res.json()["items"] == []
                assert r_tb_res.json()["active_batch"] is None

                r_tb_opt = client.get(
                    "/api/v1/tenant/assessments/results/options",
                    headers=_auth(tb_admin_tok),
                    params={"scheme_id": scheme_id},
                )
                assert r_tb_opt.status_code == 200
                assert r_tb_opt.json() == {"schemes": [], "months": [], "batches": [], "departments": []}
        finally:
            asyncio.run(cleanup_golden_sample(sample))
