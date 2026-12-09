"""考核看板聚合与结果近 6 月迷你趋势集成测试（真实 PG 18，#217）。

覆盖：
1. 权限码 assessment:dashboard:read 与菜单 tenant.assessment.dashboard 门禁
   （无权限返回 403，即使持有 assessment:result:read）；
2. 仅持 assessment:dashboard:read 的管理者可通过 /dashboard/options 获取数据范围内可见方案与月份选项；
3. /dashboard 聚合正确性：参评人数、平均分、中位数（含奇/偶人数）、最高分、最低分、环比上月增量（MoM）、
   10 分一档得分分布、固化部门平均分对比（降序）、近 12 个月趋势（剔除超窗月份与非当前生效历史批次）；
4. 严格数据范围过滤（全租户 / 单部门 / 含下级并显式拒绝子域 / 无结果部门空态）与员工调岗隔离；
5. 空数据状态（无批次月份或调用人范围内 0 行）：返回 has_data=false、participant_count=0、统计值全 null、空数组；
6. 跨租户隔离：租户 B 管理员传入租户 A scheme_id 返回空态且零信息泄露；
7. /results 返回员工近 6 个月得分序列（recent_trend）：仅取当前生效批次、按月升序、受 6 个月窗口截断，
   且严格按逐月固化部门做调岗隔离（新部门经理绝不看到调岗前旧部门的历史得分）。
"""

from __future__ import annotations

import asyncio
import secrets
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select

from app.auth.guard import get_clock
from app.auth.permissions import ASSESSMENT_DASHBOARD_READ, ASSESSMENT_RESULT_READ
from app.core.errors import ErrorCode
from app.core.secret_box import generate_encryption_key
from app.core.security import hash_password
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
from app.db.tenant.rbac import EmployeeDenyRule, TenantDataScopeType, TenantDenyRuleType
from app.engine.formulas import FormulaDefinition
from app.main import create_app
from app.modules.assessments.diff import compute_definition_hash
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


def _create_role_and_assign(
    client: TestClient,
    *,
    admin_headers: dict[str, str],
    code: str,
    name: str,
    permission_codes: list[str],
    scope_type: TenantDataScopeType,
    scope_department_ids: list[str],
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
            "field_policies": [],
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


def test_assessment_dashboard_aggregation_scopes_transfer_isolation_and_result_trends(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """全链路验证考核看板聚合、环比、分布、部门对比、12 月趋势、调岗隔离与结果表 6 月迷你趋势。"""
    now = datetime(2026, 12, 15, 10, 0, 0, tzinfo=UTC)
    enc_key = generate_encryption_key()
    storage_root = tmp_path / "storage"
    storage_root.mkdir(parents=True, exist_ok=True)
    formula = FormulaDefinition.model_validate_json((GOLDEN_OCT_DIR / "formula.json").read_text(encoding="utf-8"))
    pw_hash = hash_password(GOLDEN_ACCOUNT_PASSWORD)

    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        try:
            ta = sample.tenants["A"]
            tb = sample.tenants["B"]

            root_dept = ta.departments["root"]
            east_dept = ta.departments["east"]
            sales_1_dept = ta.departments["sales_1"]
            sales_2_dept = ta.departments["sales_2"]
            finance_dept = ta.departments["finance"]

            async def _seed_employees() -> dict[str, tuple[UUID, UUID, str]]:
                p_eng = create_platform_engine(p_url)
                p_fac = create_platform_session_factory(p_eng)
                pool = TenantEnginePool()
                specs = [
                    ("e101", "E101", "王一", sales_1_dept, "13800130101"),
                    ("e102", "E102", "李二", sales_1_dept, "13800130102"),
                    ("e201", "E201", "赵三", sales_2_dept, "13800130201"),
                    ("e202", "E202", "钱四", sales_2_dept, "13800130202"),
                    ("e301", "E301", "孙五", finance_dept, "13800130301"),
                    ("dash_s1", "DASH_S1", "一部看板经理", sales_1_dept, "13900002001"),
                    ("dash_s2", "DASH_S2", "二部看板经理", sales_2_dept, "13900002002"),
                    ("dash_east_deny", "DASH_ED", "华东拒二部", east_dept, "13900002003"),
                    ("only_result", "ONLY_RES", "仅结果权限", root_dept, "13900002004"),
                    ("res_s1", "RES_S1", "一部结果经理", sales_1_dept, "13900002005"),
                    ("res_s2", "RES_S2", "二部结果经理", sales_2_dept, "13900002006"),
                ]
                created: dict[str, tuple[UUID, UUID, str]] = {}
                try:
                    async with p_fac() as p_s:
                        acc_map: dict[str, tuple[UUID, str]] = {}
                        for key, _emp_no, name, _dept, _phone in specs:
                            acc_id = uuid4()
                            uname = f"dash_{key}_{uuid4().hex[:5]}"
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

                # 1) 租户管理员菜单包含「考核看板」
                r_me = client.get("/api/v1/session/me", headers=admin_headers)
                assert r_me.status_code == 200
                assert any(
                    m["key"] == "tenant.assessment.dashboard" and m["path"] == "/assessment/dashboard"
                    for m in r_me.json()["menus"]
                )

                # 2) 创建考核方案与已发布公式版本
                r_scheme = client.post(
                    "/api/v1/tenant/assessments/schemes",
                    headers=admin_headers,
                    json={
                        "code": "sales_dash_test",
                        "name": "销售月度看板考核",
                        "department_id": str(root_dept),
                    },
                )
                assert r_scheme.status_code == 201, r_scheme.text
                scheme_id = UUID(r_scheme.json()["id"])

                r_ver = client.post(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/versions",
                    headers=admin_headers,
                    json={
                        "effective_month": "2025-01",
                        "formula_definition": formula.model_dump(mode="json"),
                    },
                )
                assert r_ver.status_code == 201, r_ver.text
                ver_id = UUID(r_ver.json()["id"])

                # 3) 写入多月当前生效批次 + 1 个已被替代的历史批次 + 1 个超出 12 个月窗口的旧月（2025-10）
                # 关键设计：
                # - 2025-10（距 2026-11 为 13 个月前 -> 超出 12 月趋势窗，绝不可出现在 2026-11 的 monthly_trend）
                # - 2026-05（距 2026-11 为 6 个月前 -> 超出 6 月迷你趋势窗 [2026-06..2026-11]，但在 12 月看板趋势窗内）
                # - 2026-06..2026-09：在 6 月迷你趋势窗内
                # - 2026-10（当前批次）：E101(sales_1, 80), E102(sales_1, 70), E201(sales_2, 90), E301(finance, 55)
                #   另有一个 2026-10 已被替代的历史批次（is_current=False，分数极端 999），验证绝不混入看板与迷你趋势！
                # - 2026-11（E101 调岗至 sales_2！）：
                #   E101(sales_2, 108), E102(sales_1, 84), E201(sales_2, 96), E202(sales_2, 72), E301(finance, 58)
                #   全员 5 人（奇数）：[58, 72, 84, 96, 108] -> avg=83.60, median=84.00, max=108.00, min=58.00
                #   2026-10 全员 4 人（偶数）：[55, 70, 80, 90] -> avg=73.75, median=75.00, max=90.00, min=55.00
                #   MoM (2026-11 vs 2026-10):
                #     participant_count_delta = +1
                #     avg_score_delta = 83.60 - 73.75 = +9.85
                #     median_score_delta = 84.00 - 75.00 = +9.00
                #     max_score_delta = 108.00 - 90.00 = +18.00
                #     min_score_delta = 58.00 - 55.00 = +3.00
                #   2026-11 分布桶：
                #     <60: 1 (58), 60-69: 0, 70-79: 1 (72), 80-89: 1 (84), 90-100: 1 (96), >100: 1 (108)
                #   2026-11 部门对比（降序）：
                #     sales_2 (3 人: 108, 96, 72 -> avg=92.00)
                #     sales_1 (1 人: 84 -> avg=84.00)
                #     finance (1 人: 58 -> avg=58.00)
                async def _seed_batches_and_results() -> None:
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

                            initiator_id = seeded["e101"][0]
                            dept_names = {
                                sales_1_dept: "销售一部",
                                sales_2_dept: "销售二部",
                                finance_dept: "财务部",
                            }
                            emp_meta = {
                                "e101": (seeded["e101"][0], "E101", "王一"),
                                "e102": (seeded["e102"][0], "E102", "李二"),
                                "e201": (seeded["e201"][0], "E201", "赵三"),
                                "e202": (seeded["e202"][0], "E202", "钱四"),
                                "e301": (seeded["e301"][0], "E301", "孙五"),
                            }

                            pending_results: list[AssessmentResult] = []

                            def _add_batch(
                                month: str,
                                rows_spec: list[tuple[str, UUID, float]],
                                *,
                                is_current: bool = True,
                            ) -> None:
                                batch_id = uuid4()
                                t_s.add(
                                    AssessmentRunBatch(
                                        id=batch_id,
                                        scheme_id=scheme_id,
                                        assessment_month=month,
                                        formula_version_id=ver_id,
                                        fetch_config_snapshot={"data_source_code": "seed"},
                                        input_row_count=len(rows_spec),
                                        initiated_by_employee_id=initiator_id,
                                        task_business_op_id=uuid4(),
                                        status=AssessmentRunBatchStatus.SUCCEEDED.value,
                                        is_current=is_current,
                                        started_at=now,
                                        completed_at=now,
                                        created_at=now,
                                        updated_at=now,
                                    )
                                )
                                sorted_rows = sorted(rows_spec, key=lambda x: (-x[2], emp_meta[x[0]][1]))
                                dept_counters: dict[UUID, int] = {}
                                for idx, (ekey, dept_id, score) in enumerate(sorted_rows, start=1):
                                    emp_id, emp_no, emp_name = emp_meta[ekey]
                                    dept_counters[dept_id] = dept_counters.get(dept_id, 0) + 1
                                    pending_results.append(
                                        AssessmentResult(
                                            id=uuid4(),
                                            batch_id=batch_id,
                                            scheme_id=scheme_id,
                                            assessment_month=month,
                                            formula_version_id=ver_id,
                                            employee_id=emp_id,
                                            employee_no=emp_no,
                                            employee_name=emp_name,
                                            department_id=dept_id,
                                            department_name=dept_names[dept_id],
                                            total_score=Decimal(str(score)),
                                            rank=idx,
                                            department_rank=dept_counters[dept_id],
                                            metric_details=[],
                                            created_at=now,
                                        )
                                    )

                            # 超出 12 月窗口的旧月（2025-10）
                            _add_batch("2025-10", [("e101", sales_1_dept, 60.0), ("e201", sales_2_dept, 65.0)])
                            # 2026-05（在 12 月看板窗内，但超出 2026-11 的 6 月迷你趋势窗 [2026-06..2026-11]）
                            _add_batch("2026-05", [("e101", sales_1_dept, 66.0), ("e201", sales_2_dept, 76.0)])
                            # 2026-06..2026-09（同时在 6 月与 12 月窗内）
                            _add_batch("2026-06", [("e101", sales_1_dept, 70.0), ("e201", sales_2_dept, 80.0)])
                            _add_batch("2026-07", [("e101", sales_1_dept, 74.0), ("e201", sales_2_dept, 82.0)])
                            _add_batch("2026-08", [("e101", sales_1_dept, 76.0), ("e201", sales_2_dept, 85.0)])
                            _add_batch("2026-09", [("e101", sales_1_dept, 78.0), ("e201", sales_2_dept, 88.0)])
                            # 2026-10 已被替代的历史批次（高分干扰项，is_current=False）
                            _add_batch(
                                "2026-10",
                                [("e101", sales_1_dept, 999.0), ("e201", sales_2_dept, 999.0)],
                                is_current=False,
                            )
                            # 2026-10 当前生效批次（E101 仍在 sales_1）
                            _add_batch(
                                "2026-10",
                                [
                                    ("e101", sales_1_dept, 80.0),
                                    ("e102", sales_1_dept, 70.0),
                                    ("e201", sales_2_dept, 90.0),
                                    ("e301", finance_dept, 55.0),
                                ],
                                is_current=True,
                            )
                            # 2026-11 当前生效批次（E101 已调岗至 sales_2！）
                            _add_batch(
                                "2026-11",
                                [
                                    ("e101", sales_2_dept, 108.0),
                                    ("e102", sales_1_dept, 84.0),
                                    ("e201", sales_2_dept, 96.0),
                                    ("e202", sales_2_dept, 72.0),
                                    ("e301", finance_dept, 58.0),
                                ],
                                is_current=True,
                            )
                            await t_s.flush()
                            t_s.add_all(pending_results)
                            await t_s.commit()
                    finally:
                        await pool.dispose_all()
                        await p_eng.dispose()

                asyncio.run(_seed_batches_and_results())

                # 4) 分配角色（分别只授 assessment:dashboard:read 或 assessment:result:read，验证独立权限闭环）
                _create_role_and_assign(
                    client,
                    admin_headers=admin_headers,
                    code="dash_s1_only",
                    name="一部看板",
                    permission_codes=[ASSESSMENT_DASHBOARD_READ],
                    scope_type=TenantDataScopeType.DEPARTMENT,
                    scope_department_ids=[],
                    employee_id=seeded["dash_s1"][0],
                    assign_department_id=sales_1_dept,
                )
                _create_role_and_assign(
                    client,
                    admin_headers=admin_headers,
                    code="dash_s2_only",
                    name="二部看板",
                    permission_codes=[ASSESSMENT_DASHBOARD_READ],
                    scope_type=TenantDataScopeType.DEPARTMENT,
                    scope_department_ids=[],
                    employee_id=seeded["dash_s2"][0],
                    assign_department_id=sales_2_dept,
                )
                _create_role_and_assign(
                    client,
                    admin_headers=admin_headers,
                    code="dash_east_sub",
                    name="华东看板",
                    permission_codes=[ASSESSMENT_DASHBOARD_READ],
                    scope_type=TenantDataScopeType.DEPARTMENT_AND_BELOW,
                    scope_department_ids=[],
                    employee_id=seeded["dash_east_deny"][0],
                    assign_department_id=east_dept,
                )
                _create_role_and_assign(
                    client,
                    admin_headers=admin_headers,
                    code="only_result_no_dash",
                    name="仅结果无看板",
                    permission_codes=[ASSESSMENT_RESULT_READ],
                    scope_type=TenantDataScopeType.ALL,
                    scope_department_ids=[],
                    employee_id=seeded["only_result"][0],
                    assign_department_id=root_dept,
                )
                _create_role_and_assign(
                    client,
                    admin_headers=admin_headers,
                    code="res_s1_trend",
                    name="一部结果趋势",
                    permission_codes=[ASSESSMENT_RESULT_READ],
                    scope_type=TenantDataScopeType.DEPARTMENT,
                    scope_department_ids=[],
                    employee_id=seeded["res_s1"][0],
                    assign_department_id=sales_1_dept,
                )
                _create_role_and_assign(
                    client,
                    admin_headers=admin_headers,
                    code="res_s2_trend",
                    name="二部结果趋势",
                    permission_codes=[ASSESSMENT_RESULT_READ],
                    scope_type=TenantDataScopeType.DEPARTMENT,
                    scope_department_ids=[],
                    employee_id=seeded["res_s2"][0],
                    assign_department_id=sales_2_dept,
                )

                # 为 dash_east_deny 添加 sales_2 域上的 assessment:dashboard:read 拒绝规则
                from sqlalchemy import text as sa_text

                async def _add_deny_rule() -> None:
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
                                    employee_id=seeded["dash_east_deny"][0],
                                    department_id=sales_2_dept,
                                    rule_type=TenantDenyRuleType.PERMISSION.value,
                                    permission_code=ASSESSMENT_DASHBOARD_READ,
                                    created_by_employee_id=seeded["e101"][0],
                                )
                            )
                            await t_s.execute(sa_text("UPDATE policy_version SET version = version + 1"))
                            await t_s.commit()
                    finally:
                        await pool.dispose_all()
                        await p_eng.dispose()

                asyncio.run(_add_deny_rule())

                dash_s1_tok = _login_tenant(client, username=seeded["dash_s1"][2], tenant_id=ta.tenant_id)
                dash_s2_tok = _login_tenant(client, username=seeded["dash_s2"][2], tenant_id=ta.tenant_id)
                dash_ed_tok = _login_tenant(client, username=seeded["dash_east_deny"][2], tenant_id=ta.tenant_id)
                only_res_tok = _login_tenant(client, username=seeded["only_result"][2], tenant_id=ta.tenant_id)
                res_s1_tok = _login_tenant(client, username=seeded["res_s1"][2], tenant_id=ta.tenant_id)
                res_s2_tok = _login_tenant(client, username=seeded["res_s2"][2], tenant_id=ta.tenant_id)

                # === A) 无 assessment:dashboard:read 权限（即使持有 assessment:result:read）-> 403 ===
                for path in ("/api/v1/tenant/assessments/dashboard/options", "/api/v1/tenant/assessments/dashboard"):
                    r_forb = client.get(path, headers=_auth(only_res_tok))
                    assert r_forb.status_code == 403, r_forb.text
                    assert r_forb.json()["code"] == ErrorCode.PERMISSION_DENIED.value

                # === B) 仅持 assessment:dashboard:read 可正常访问 /dashboard/options ===
                r_opt_s1 = client.get(
                    "/api/v1/tenant/assessments/dashboard/options",
                    headers=_auth(dash_s1_tok),
                    params={"scheme_id": str(scheme_id)},
                )
                assert r_opt_s1.status_code == 200, r_opt_s1.text
                opt_s1 = r_opt_s1.json()
                assert [s["id"] for s in opt_s1["schemes"]] == [str(scheme_id)]
                assert opt_s1["default_scheme_id"] == str(scheme_id)
                assert opt_s1["default_month"] == "2026-11"
                assert opt_s1["months"][0] == "2026-11"
                assert "2026-10" in opt_s1["months"]

                # 传入不可见（不存在）的方案：回落到默认可见方案，月份同样按回落后的方案返回，不出现方案与月份错配
                r_opt_fallback = client.get(
                    "/api/v1/tenant/assessments/dashboard/options",
                    headers=_auth(dash_s1_tok),
                    params={"scheme_id": str(uuid4())},
                )
                assert r_opt_fallback.status_code == 200, r_opt_fallback.text
                opt_fallback = r_opt_fallback.json()
                assert opt_fallback["default_scheme_id"] == str(scheme_id)
                assert opt_fallback["months"] == opt_s1["months"]
                assert opt_fallback["default_month"] == "2026-11"

                # === C) 全租户管理员看板 2026-11 精确聚合校验 ===
                r_admin_nov = client.get(
                    "/api/v1/tenant/assessments/dashboard",
                    headers=admin_headers,
                    params={"scheme_id": str(scheme_id), "assessment_month": "2026-11"},
                )
                assert r_admin_nov.status_code == 200, r_admin_nov.text
                d_nov = r_admin_nov.json()
                assert d_nov["has_data"] is True
                assert d_nov["scheme_id"] == str(scheme_id)
                assert d_nov["scheme_code"] == "sales_dash_test"
                assert d_nov["assessment_month"] == "2026-11"
                kpi = d_nov["kpi"]
                assert kpi["participant_count"] == 5
                assert kpi["avg_score"] == 83.6
                assert kpi["median_score"] == 84.0
                assert kpi["max_score"] == 108.0
                assert kpi["min_score"] == 58.0
                # MoM 对比 2026-10 当前生效批次（排除历史 999 批次！）
                assert kpi["previous_month"] == "2026-10"
                assert kpi["previous_participant_count"] == 4
                assert kpi["participant_count_delta"] == 1
                assert kpi["previous_avg_score"] == 73.75
                assert kpi["avg_score_delta"] == 9.85
                assert kpi["previous_median_score"] == 75.0
                assert kpi["median_score_delta"] == 9.0
                assert kpi["previous_max_score"] == 90.0
                assert kpi["max_score_delta"] == 18.0
                assert kpi["previous_min_score"] == 55.0
                assert kpi["min_score_delta"] == 3.0

                # 10 分一档得分分布：11 档（含 10 分以下与 100 分以上）覆盖全部，总人数 == 5
                buckets = {b["key"]: b["count"] for b in d_nov["score_distribution"]}
                assert buckets == {
                    "lt_10": 0,
                    "10_19": 0,
                    "20_29": 0,
                    "30_39": 0,
                    "40_49": 0,
                    "50_59": 1,
                    "60_69": 0,
                    "70_79": 1,
                    "80_89": 1,
                    "90_100": 1,
                    "gt_100": 1,
                }
                assert sum(buckets.values()) == 5

                # 部门平均分对比（按均分降序）
                actual_dept_avgs = [
                    (dept["department_id"], dept["participant_count"], dept["avg_score"])
                    for dept in d_nov["department_averages"]
                ]
                assert actual_dept_avgs == [
                    (str(sales_2_dept), 3, 92.0),
                    (str(sales_1_dept), 1, 84.0),
                    (str(finance_dept), 1, 58.0),
                ]

                # 近 12 个月趋势：包含 2026-05..2026-11（共 7 个月），严格排除超出 12 月窗的 2025-10
                trend_months = [pt["assessment_month"] for pt in d_nov["monthly_trend"]]
                assert trend_months == ["2026-05", "2026-06", "2026-07", "2026-08", "2026-09", "2026-10", "2026-11"]
                trend_by_month = {pt["assessment_month"]: pt for pt in d_nov["monthly_trend"]}
                assert trend_by_month["2026-10"]["avg_score"] == 73.75
                assert trend_by_month["2026-10"]["participant_count"] == 4
                assert trend_by_month["2026-11"]["avg_score"] == 83.6
                assert trend_by_month["2026-11"]["participant_count"] == 5

                # === D) 偶数人数中位数 + 严格数据范围过滤 + 调岗隔离 ===
                # sales_2 经理看 2026-11：仅见 sales_2 的 3 人（E101=108, E201=96, E202=72）-> avg=92, median=96
                # 且 2026-10（上月与 12 月趋势中）仅含 E201=90（不含当时还在 sales_1 的 E101！）
                r_s2_nov = client.get(
                    "/api/v1/tenant/assessments/dashboard",
                    headers=_auth(dash_s2_tok),
                    params={"scheme_id": str(scheme_id), "assessment_month": "2026-11"},
                )
                assert r_s2_nov.status_code == 200, r_s2_nov.text
                d_s2 = r_s2_nov.json()
                assert d_s2["has_data"] is True
                assert d_s2["kpi"]["participant_count"] == 3
                assert d_s2["kpi"]["avg_score"] == 92.0
                assert d_s2["kpi"]["median_score"] == 96.0
                assert d_s2["kpi"]["max_score"] == 108.0
                assert d_s2["kpi"]["min_score"] == 72.0
                assert d_s2["kpi"]["previous_participant_count"] == 1
                assert d_s2["kpi"]["previous_avg_score"] == 90.0
                assert d_s2["kpi"]["avg_score_delta"] == 2.0
                assert [dept["department_id"] for dept in d_s2["department_averages"]] == [str(sales_2_dept)]
                s2_oct_pt = next(pt for pt in d_s2["monthly_trend"] if pt["assessment_month"] == "2026-10")
                assert s2_oct_pt["participant_count"] == 1
                assert s2_oct_pt["avg_score"] == 90.0

                # sales_1 经理看 2026-11：仅见 sales_1 的 1 人（E102=84），
                # 上月 2026-10 见 E101=80 & E102=70（偶数中位数 75）
                r_s1_nov = client.get(
                    "/api/v1/tenant/assessments/dashboard",
                    headers=_auth(dash_s1_tok),
                    params={"scheme_id": str(scheme_id), "assessment_month": "2026-11"},
                )
                assert r_s1_nov.status_code == 200, r_s1_nov.text
                d_s1 = r_s1_nov.json()
                assert d_s1["kpi"]["participant_count"] == 1
                assert d_s1["kpi"]["avg_score"] == 84.0
                assert d_s1["kpi"]["previous_participant_count"] == 2
                assert d_s1["kpi"]["previous_avg_score"] == 75.0
                assert d_s1["kpi"]["previous_median_score"] == 75.0
                assert d_s1["kpi"]["avg_score_delta"] == 9.0
                assert [dept["department_id"] for dept in d_s1["department_averages"]] == [str(sales_1_dept)]

                # 华东含下级但显式拒绝 sales_2：与 sales_1 经理看到完全一致（排除 sales_2 与 finance）
                r_ed_nov = client.get(
                    "/api/v1/tenant/assessments/dashboard",
                    headers=_auth(dash_ed_tok),
                    params={"scheme_id": str(scheme_id), "assessment_month": "2026-11"},
                )
                assert r_ed_nov.status_code == 200, r_ed_nov.text
                assert r_ed_nov.json()["kpi"]["participant_count"] == 1
                assert [dept["department_id"] for dept in r_ed_nov.json()["department_averages"]] == [str(sales_1_dept)]

                # === E) 空态（无批次月份 / 缺参自动定位 / 跨租户隔离） ===
                # 省略 scheme_id 与 assessment_month 自动定位到最新方案与最新月份（2026-11）
                r_auto = client.get("/api/v1/tenant/assessments/dashboard", headers=admin_headers)
                assert r_auto.status_code == 200, r_auto.text
                assert r_auto.json()["has_data"] is True
                assert r_auto.json()["scheme_id"] == str(scheme_id)
                assert r_auto.json()["assessment_month"] == "2026-11"

                r_empty = client.get(
                    "/api/v1/tenant/assessments/dashboard",
                    headers=admin_headers,
                    params={"scheme_id": str(scheme_id), "assessment_month": "2026-01"},
                )
                assert r_empty.status_code == 200, r_empty.text
                e_body = r_empty.json()
                assert e_body["has_data"] is False
                assert e_body["kpi"]["participant_count"] == 0
                assert e_body["kpi"]["avg_score"] is None
                assert e_body["kpi"]["median_score"] is None
                assert e_body["kpi"]["max_score"] is None
                assert e_body["kpi"]["min_score"] is None
                assert e_body["score_distribution"] == []
                assert e_body["department_averages"] == []
                assert e_body["monthly_trend"] == []

                # 租户 B 管理员传入租户 A 的 scheme_id -> 200 空态且零信息泄露（不泄露 scheme_code / scheme_name）
                r_cross = client.get(
                    "/api/v1/tenant/assessments/dashboard",
                    headers=_auth(tb_admin_tok),
                    params={"scheme_id": str(scheme_id), "assessment_month": "2026-11"},
                )
                assert r_cross.status_code == 200, r_cross.text
                c_body = r_cross.json()
                assert c_body["has_data"] is False
                assert c_body["scheme_code"] is None
                assert c_body["scheme_name"] is None
                assert c_body["kpi"]["participant_count"] == 0
                assert c_body["score_distribution"] == []

                # === F) 结果表每行近 6 个月得分序列（recent_trend）与调岗隔离 ===
                # 1) 全租户管理员查 2026-11：E101 近 6 月应为 2026-06..2026-11 共 6 期
                #    （排除 2026-05 与 2025-10 及 999 历史批次）
                r_res_admin = client.get(
                    "/api/v1/tenant/assessments/results",
                    headers=admin_headers,
                    params={"scheme_id": str(scheme_id), "assessment_month": "2026-11"},
                )
                assert r_res_admin.status_code == 200, r_res_admin.text
                admin_by_no = {item["employee_no"]: item for item in r_res_admin.json()["items"]}
                assert admin_by_no["E101"]["recent_trend"] == [
                    {"assessment_month": "2026-06", "total_score": 70.0},
                    {"assessment_month": "2026-07", "total_score": 74.0},
                    {"assessment_month": "2026-08", "total_score": 76.0},
                    {"assessment_month": "2026-09", "total_score": 78.0},
                    {"assessment_month": "2026-10", "total_score": 80.0},
                    {"assessment_month": "2026-11", "total_score": 108.0},
                ]
                assert admin_by_no["E201"]["recent_trend"] == [
                    {"assessment_month": "2026-06", "total_score": 80.0},
                    {"assessment_month": "2026-07", "total_score": 82.0},
                    {"assessment_month": "2026-08", "total_score": 85.0},
                    {"assessment_month": "2026-09", "total_score": 88.0},
                    {"assessment_month": "2026-10", "total_score": 90.0},
                    {"assessment_month": "2026-11", "total_score": 96.0},
                ]

                # 2) 二部经理查 2026-11：E101 在 2026-06..2026-10 均属于 sales_1，
                #    因此二部经理看到的 E101 recent_trend 只能含 2026-11（绝不泄露调岗前在一部的历史得分！），
                #    而一直在二部的 E201 可看到完整的 6 个月趋势！
                r_res_s2 = client.get(
                    "/api/v1/tenant/assessments/results",
                    headers=_auth(res_s2_tok),
                    params={"scheme_id": str(scheme_id), "assessment_month": "2026-11"},
                )
                assert r_res_s2.status_code == 200, r_res_s2.text
                s2_by_no = {item["employee_no"]: item for item in r_res_s2.json()["items"]}
                assert s2_by_no["E101"]["recent_trend"] == [
                    {"assessment_month": "2026-11", "total_score": 108.0},
                ]
                assert len(s2_by_no["E201"]["recent_trend"]) == 6

                # 3) 一部经理查 2026-10：E101 在 2026-05..2026-10 均属一部，但 2026-11 已调岗至二部，
                #    因此一部经理查 2026-10 时 E101 的近 6 月窗口为 [2026-05..2026-10]（6 期），绝不含 2026-11！
                r_res_s1 = client.get(
                    "/api/v1/tenant/assessments/results",
                    headers=_auth(res_s1_tok),
                    params={"scheme_id": str(scheme_id), "assessment_month": "2026-10"},
                )
                assert r_res_s1.status_code == 200, r_res_s1.text
                s1_by_no = {item["employee_no"]: item for item in r_res_s1.json()["items"]}
                assert [pt["assessment_month"] for pt in s1_by_no["E101"]["recent_trend"]] == [
                    "2026-05",
                    "2026-06",
                    "2026-07",
                    "2026-08",
                    "2026-09",
                    "2026-10",
                ]
        finally:
            asyncio.run(cleanup_golden_sample(sample))
