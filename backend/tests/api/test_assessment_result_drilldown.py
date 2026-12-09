"""得分下钻逐指标明细接口与中文计算步骤说明集成测试（真实 PG 18，#215）。

覆盖：
1. 纯函数算子中文计算步骤说明器（ratio / achievement_rate 正逆向与零值回退 / piecewise_score 线性与阶梯与兜底 /
   adjustment 加减与空值填充 / cap_floor 封顶、保底与未触发 / custom 自定义算子）；
2. GET /api/v1/tenant/assessments/results/{result_id} 全链路：
   - 返回结果头信息、公式版本追溯信息、输入快照追溯信息与逐指标明细（raw_values、带中文标签的 raw_inputs、
     achievement_rate、unclamped_score、final_metric_score、weight、weighted_score、source_excerpt、calculation_steps）；
   - 包含封顶裁剪触发（unclamped_score > final_metric_score）与逆向零缺陷回退场景；
3. 数据范围拒绝（含员工调岗后历史固化部门隔离、同域拒绝优先、不存在 ID 均返回 404 NOT_FOUND 防存在性泄露）与无权限 403；
4. 跨租户 404 隔离（租户 B 管理员访问租户 A 结果 ID 返回 404 NOT_FOUND 且零数据泄露）；
5. 统一字段策略（plain / mask / hide）与明文查看写入 EMPLOYEE_SENSITIVE_VIEWED(view="detail") 数据访问审计；
6. 供 #218 复用的内部服务接缝 load_scoped_assessment_result_detail（include_sensitive_fields=False 不暴露手机号）。
"""

from __future__ import annotations

import asyncio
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
from sqlalchemy.pool import NullPool

from app.auth.field_policy import FIELD_EMPLOYEE_PHONE, FieldPolicyLevel
from app.auth.guard import get_clock
from app.auth.permissions import ASSESSMENT_RESULT_READ
from app.auth.tenant_audit import TenantAuditAction
from app.core.errors import ErrorCode
from app.core.secret_box import SecretBox, generate_encryption_key
from app.core.security import hash_password
from app.core.settings import AppEnv, Settings
from app.db.platform.accounts import PlatformAccount
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.platform.tenants import TenantMembership, TenantMembershipStatus
from app.db.tenant.assessments import AssessmentFormulaVersion, AssessmentFormulaVersionStatus
from app.db.tenant.audit import TenantAuditEvent
from app.db.tenant.employees import Employee, EmployeeType
from app.db.tenant.rbac import EmployeeDenyRule, PolicyVersion, TenantDataScopeType, TenantDenyRuleType
from app.engine.formulas import FormulaDefinition
from app.engine.formulas.models import (
    AchievementRateStep,
    AdjustmentStep,
    CapFloorStep,
    CustomOperatorStep,
    PiecewiseBand,
    PiecewiseScoreStep,
    RatioStep,
)
from app.main import create_app
from app.modules.assessments.diff import compute_definition_hash
from app.modules.assessments.results_service import (
    explain_metric_calculation_steps,
    load_scoped_assessment_result_detail,
)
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

GOLDEN_NOV_DIR = Path(__file__).resolve().parents[1] / "golden" / "2026_11"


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
    ro_user = f"dd_ro_{uuid4().hex[:10]}"
    ro_password = f"DdRoPass#{uuid4().hex[:12]}"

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
                        CREATE TABLE monthly_sales_nov (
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


def test_explain_metric_calculation_steps_covers_all_operators() -> None:
    """验证 6 类算子（含线性/阶梯/正逆向/零值回退/加减分空值/封顶保底/自定义算子）的中文步骤解释与中间值。"""
    labels = {
        "sales_actual": "实际销售额",
        "sales_target": "目标销售额",
        "bonus_points": "奖惩加减分",
        "penalty": "违规扣分",
        "collected_amount": "回款金额",
        "billed_amount": "开票金额",
        "defect_actual": "实际客诉缺陷件数",
        "defect_target": "目标客诉缺陷上限",
    }

    # 1) achievement_rate (higher_is_better) -> piecewise_score (linear) -> adjustment (add) -> cap_floor (封顶触发)
    steps_linear_cap = explain_metric_calculation_steps(
        steps=[
            AchievementRateStep(actual_column="sales_actual", target_column="sales_target"),
            PiecewiseScoreStep(
                mode="linear",
                default_score=0.0,
                bands=[
                    PiecewiseBand(
                        min_value=1.0,
                        max_value=1.3,
                        include_min=True,
                        include_max=True,
                        score=100.0,
                        end_score=115.0,
                    ),
                ],
            ),
            AdjustmentStep(column="bonus_points", operation="add", null_fill=0.0),
            CapFloorStep(min_score=0.0, max_score=115.0),
        ],
        raw_values={"sales_actual": 124000.0, "sales_target": 100000.0, "bonus_points": 10.0},
        input_labels=labels,
        final_metric_score=115.0,
    )
    assert len(steps_linear_cap) == 4
    assert steps_linear_cap[0].op == "achievement_rate"
    assert steps_linear_cap[0].output_value == pytest.approx(1.24)
    assert "实际销售额" in steps_linear_cap[0].description
    assert "124%" in steps_linear_cap[0].description
    assert steps_linear_cap[1].op == "piecewise_score"
    assert steps_linear_cap[1].output_value == pytest.approx(112.0)
    assert "线性插值" in steps_linear_cap[1].description
    assert steps_linear_cap[2].op == "adjustment"
    assert steps_linear_cap[2].output_value == pytest.approx(122.0)
    assert "奖惩加减分" in steps_linear_cap[2].description
    assert steps_linear_cap[3].op == "cap_floor"
    assert steps_linear_cap[3].output_value == pytest.approx(115.0)
    assert "封顶" in steps_linear_cap[3].description

    # 2) ratio (零分母回退) -> piecewise_score (step 兜底) -> adjustment (subtract + null_fill) -> cap_floor (保底触发)
    steps_zero_floor = explain_metric_calculation_steps(
        steps=[
            RatioStep(
                numerator_column="collected_amount",
                denominator_column="billed_amount",
                zero_denominator_fallback=0.0,
            ),
            PiecewiseScoreStep(
                mode="step",
                default_score=40.0,
                bands=[PiecewiseBand(min_value=0.8, max_value=None, include_min=True, include_max=False, score=80.0)],
            ),
            AdjustmentStep(column="penalty", operation="subtract", null_fill=15.0),
            CapFloorStep(min_score=30.0, max_score=100.0),
        ],
        raw_values={"collected_amount": 50000.0, "billed_amount": 0.0, "penalty": None},
        input_labels=labels,
        final_metric_score=30.0,
    )
    assert len(steps_zero_floor) == 4
    assert "回退" in steps_zero_floor[0].description
    assert steps_zero_floor[0].output_value == pytest.approx(0.0)
    assert "兜底" in steps_zero_floor[1].description
    assert steps_zero_floor[1].output_value == pytest.approx(40.0)
    assert "扣减" in steps_zero_floor[2].description
    assert steps_zero_floor[2].output_value == pytest.approx(25.0)
    assert "保底" in steps_zero_floor[3].description
    assert steps_zero_floor[3].output_value == pytest.approx(30.0)

    # 3) achievement_rate (lower_is_better 零缺陷回退) + custom operator
    steps_lower_custom = explain_metric_calculation_steps(
        steps=[
            AchievementRateStep(
                actual_column="defect_actual",
                target_column="defect_target",
                direction="lower_is_better",
                zero_target_fallback=0.0,
                zero_actual_lower_is_better_fallback=1.5,
            ),
            CustomOperatorStep(operator_name="special_bonus_curve", params={"factor": 1.2}),
        ],
        raw_values={"defect_actual": 0.0, "defect_target": 5.0},
        input_labels=labels,
        final_metric_score=100.0,
    )
    assert len(steps_lower_custom) == 2
    assert steps_lower_custom[0].output_value == pytest.approx(1.5)
    assert "逆向" in steps_lower_custom[0].description
    assert steps_lower_custom[1].op == "custom"
    assert "special_bonus_curve" in steps_lower_custom[1].description


def test_assessment_result_drilldown_end_to_end_scope_field_policy_and_isolation(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """真实 PG 18 集成验证得分下钻接口、中文步骤、公式/快照追溯、调岗后范围拒绝、字段策略与审计、跨租户 404 隔离。"""
    now = datetime.now(UTC)
    enc_key = generate_encryption_key()
    storage_root = tmp_path / "storage"
    storage_root.mkdir(parents=True, exist_ok=True)
    biz_db_name = f"dd_biz_{uuid4().hex[:8]}"
    formula = FormulaDefinition.model_validate_json((GOLDEN_NOV_DIR / "formula.json").read_text(encoding="utf-8"))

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

            pw_hash = hash_password(GOLDEN_ACCOUNT_PASSWORD)

            async def _seed_employees() -> dict[str, tuple[UUID, UUID, str]]:
                p_eng = create_platform_engine(p_url)
                p_fac = create_platform_session_factory(p_eng)
                pool = TenantEnginePool()
                specs = [
                    ("e101", "E101", "王旧名", sales_1_dept, "13800130101"),
                    ("e201", "E201", "赵华南", sales_2_dept, "13800130201"),
                    ("e301", "E301", "周财务", finance_dept, "13800130301"),
                    ("mgr_s1", "MGR_S1", "一部经理", sales_1_dept, "13900001001"),
                    ("mgr_s2", "MGR_S2", "二部经理", sales_2_dept, "13900001002"),
                    ("mgr_east", "MGR_EAST", "华东总监", east_dept, "13900001003"),
                    ("mgr_deny", "MGR_DENY", "被拒经理", east_dept, "13900001005"),
                    ("no_perm", "NO_PERM", "无权成员", sales_1_dept, "13900001006"),
                ]
                created: dict[str, tuple[UUID, UUID, str]] = {}
                try:
                    async with p_fac() as p_s:
                        acc_map: dict[str, tuple[UUID, str]] = {}
                        for key, _emp_no, name, _dept, _phone in specs:
                            acc_id = uuid4()
                            uname = f"dd_{key}_{uuid4().hex[:5]}"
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

            # E101: sales_actual=124000/100000(124% -> 112分) + bonus 10 -> 122分 -> 封顶 115分；
            #       collected=96000/100000(96% -> 100分)；defect_actual=0(逆向零缺陷回退 1.5 -> 100分)
            _exec_biz_sql(
                platform_admin_url,
                db_name=biz_db_name,
                statements=[
                    """
                    INSERT INTO monthly_sales_nov VALUES
                    ('2026-11', 'E101', 'S1', 124000, 100000, 10.0, 96000, 100000, 0.0, 5.0),
                    ('2026-11', 'E201', 'S2', 90000,  100000, 0.0,  85000, 100000, 4.0, 5.0),
                    ('2026-11', 'E301', 'FIN', 60000, 100000, -5.0, 70000, 100000, 10.0, 5.0)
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

                r_ds = client.post(
                    "/api/v1/tenant/data-sources",
                    headers=admin_headers,
                    json={
                        "code": "dd_dw",
                        "name": "下钻测试业务库",
                        "db_kind": "postgresql",
                        "host": pg_host,
                        "port": pg_port,
                        "database_name": pg_db,
                        "schema_name": "public",
                        "username": pg_user,
                        "password": pg_pass,
                        "ssl_mode": "disable",
                        "allowed_tables": ["monthly_sales_nov"],
                    },
                )
                assert r_ds.status_code == 201, r_ds.text
                ds_id = r_ds.json()["id"]

                r_scheme = client.post(
                    "/api/v1/tenant/assessments/schemes",
                    headers=admin_headers,
                    json={
                        "code": "sales_dd_test",
                        "name": "销售月度下钻考核方案",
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
                            "bonus_points, collected_amount, billed_amount, defect_actual, defect_target "
                            "FROM monthly_sales_nov WHERE effective_month = $effective_month ORDER BY employee_no ASC"
                        ),
                    },
                )
                assert r_fc.status_code == 200, r_fc.text

                r_ver = client.post(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/versions",
                    headers=admin_headers,
                    json={
                        "effective_month": "2026-11",
                        "formula_definition": formula.model_dump(mode="json"),
                    },
                )
                assert r_ver.status_code == 201, r_ver.text
                ver_id = UUID(r_ver.json()["id"])
                expected_formula_hash = compute_definition_hash(formula)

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
                            ver.definition_hash = expected_formula_hash
                            ver.confirmed_metric_codes = [m.code for m in formula.metrics]
                            ver.trial_passed = True
                            ver.trial_passed_hash = expected_formula_hash
                            ver.status = AssessmentFormulaVersionStatus.PUBLISHED.value
                            ver.published_at = now
                            ver.published_approval_id = uuid4()
                            await t_s.commit()
                    finally:
                        await pool.dispose_all()
                        await p_eng.dispose()

                asyncio.run(_publish_formula())

                r_run = client.post(
                    "/api/v1/tenant/assessments/runs",
                    headers=admin_headers,
                    json={"scheme_id": scheme_id, "assessment_month": "2026-11"},
                )
                assert r_run.status_code == 202, r_run.text
                batch_id = r_run.json()["id"]
                asyncio.run(_relay_and_drain(p_url, tenant_id=ta.tenant_id, storage_root=storage_root, enc_key=enc_key))

                r_list = client.get(
                    "/api/v1/tenant/assessments/results",
                    headers=admin_headers,
                    params={"scheme_id": scheme_id, "assessment_month": "2026-11"},
                )
                assert r_list.status_code == 200, r_list.text
                by_no = {item["employee_no"]: item for item in r_list.json()["items"]}
                e101_result_id = by_no["E101"]["id"]
                e201_result_id = by_no["E201"]["id"]
                e301_result_id = by_no["E301"]["id"]

                # === 1) 完整得分下钻返回：头信息、公式版本、输入快照、3 项逐指标明细与中文步骤 ===
                r_dd = client.get(
                    f"/api/v1/tenant/assessments/results/{e101_result_id}",
                    headers=admin_headers,
                )
                assert r_dd.status_code == 200, r_dd.text
                dd = r_dd.json()
                assert dd["id"] == e101_result_id
                assert dd["batch_id"] == batch_id
                assert dd["is_current_batch"] is True
                assert dd["scheme_code"] == "sales_dd_test"
                assert dd["scheme_name"] == "销售月度下钻考核方案"
                assert dd["assessment_month"] == "2026-11"
                assert dd["employee_no"] == "E101"
                assert dd["employee_name"] == "王旧名"
                assert dd["department_id"] == str(sales_1_dept)
                assert dd["total_score"] == pytest.approx(107.5)
                assert dd["rank"] == 1
                assert dd["department_rank"] == 1

                # 公式版本追溯
                fv = dd["formula_version"]
                assert fv["formula_version_id"] == str(ver_id)
                assert fv["version_no"] == 1
                assert fv["effective_month"] == "2026-11"
                assert fv["published_at"] is not None
                assert fv["formula_sha256"] == expected_formula_hash
                assert fv["precision_scale"] == 2
                assert fv["max_total_score"] == pytest.approx(110.0)

                # 输入快照追溯
                snap = dd["input_snapshot"]
                assert snap["input_row_count"] == 3
                assert isinstance(snap["input_snapshot_sha256"], str)
                assert len(snap["input_snapshot_sha256"]) == 64
                assert isinstance(snap["input_snapshot_storage_key"], str)
                assert snap["input_snapshot_storage_key"]

                # 逐指标明细与中文计算步骤
                assert len(dd["metrics"]) == 3
                m_sales = dd["metrics"][0]
                assert m_sales["metric_code"] == "sales_achievement"
                assert m_sales["metric_name"] == "销售业绩达成"
                assert m_sales["raw_values"] == {
                    "sales_actual": 124000.0,
                    "sales_target": 100000.0,
                    "bonus_points": 10.0,
                }
                assert [ri["label"] for ri in m_sales["raw_inputs"]] == ["实际销售额", "目标销售额", "奖惩加减分"]
                assert m_sales["achievement_rate"] == pytest.approx(1.24)
                assert m_sales["unclamped_score"] == pytest.approx(122.0)
                assert m_sales["final_metric_score"] == pytest.approx(115.0)
                assert m_sales["weight"] == pytest.approx(0.5)
                assert m_sales["weighted_score"] == pytest.approx(57.5)
                assert "11 月起销售业绩权重调整为 50%" in m_sales["source_excerpt"]
                assert len(m_sales["calculation_steps"]) == 4
                assert "124%" in m_sales["calculation_steps"][0]["description"]
                assert "线性插值" in m_sales["calculation_steps"][1]["description"]
                assert "奖惩加减分" in m_sales["calculation_steps"][2]["description"]
                assert "封顶" in m_sales["calculation_steps"][3]["description"]

                m_defect = dd["metrics"][2]
                assert m_defect["metric_code"] == "defect_control"
                assert m_defect["achievement_rate"] == pytest.approx(1.5)
                assert m_defect["final_metric_score"] == pytest.approx(100.0)
                assert "逆向" in m_defect["calculation_steps"][0]["description"]

                # === 2) 配置角色与调岗：验证范围拒绝 404（含调岗固化部门隔离）、字段策略 plain/mask/hide 与审计 ===
                _create_role_and_assign(
                    client,
                    admin_headers=admin_headers,
                    code="dd_s1_hide",
                    name="一部隐藏手机",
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
                    code="dd_s2_mask",
                    name="二部脱敏手机",
                    permission_codes=[ASSESSMENT_RESULT_READ],
                    scope_type=TenantDataScopeType.DEPARTMENT,
                    scope_department_ids=[],
                    field_policies=[{"field_key": FIELD_EMPLOYEE_PHONE, "level": FieldPolicyLevel.MASK.value}],
                    employee_id=seeded["mgr_s2"][0],
                    assign_department_id=sales_2_dept,
                )
                _create_role_and_assign(
                    client,
                    admin_headers=admin_headers,
                    code="dd_east_sub_mask",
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
                    code="dd_s1_plain",
                    name="一部明文",
                    permission_codes=[ASSESSMENT_RESULT_READ],
                    scope_type=TenantDataScopeType.DEPARTMENT,
                    scope_department_ids=[],
                    field_policies=[{"field_key": FIELD_EMPLOYEE_PHONE, "level": FieldPolicyLevel.PLAIN.value}],
                    employee_id=seeded["mgr_east"][0],
                    assign_department_id=sales_1_dept,
                )
                _create_role_and_assign(
                    client,
                    admin_headers=admin_headers,
                    code="dd_east_deny",
                    name="华东待拒",
                    permission_codes=[ASSESSMENT_RESULT_READ],
                    scope_type=TenantDataScopeType.DEPARTMENT_AND_BELOW,
                    scope_department_ids=[],
                    field_policies=[],
                    employee_id=seeded["mgr_deny"][0],
                    assign_department_id=east_dept,
                )

                # 调岗 E101 (sales_1 -> sales_2) 并改名「王新名」，同时为 mgr_deny 加 sales_2 拒绝规则
                async def _transfer_and_deny() -> None:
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
                            pv = (
                                await t_s.execute(select(PolicyVersion).where(PolicyVersion.id == 1).with_for_update())
                            ).scalar_one()
                            pv.version += 1
                            await t_s.commit()
                    finally:
                        await pool.dispose_all()
                        await p_eng.dispose()

                asyncio.run(_transfer_and_deny())

                mgr_s1_tok = _login_tenant(client, username=seeded["mgr_s1"][2], tenant_id=ta.tenant_id)
                mgr_s2_tok = _login_tenant(client, username=seeded["mgr_s2"][2], tenant_id=ta.tenant_id)
                mgr_east_tok = _login_tenant(client, username=seeded["mgr_east"][2], tenant_id=ta.tenant_id)
                mgr_deny_tok = _login_tenant(client, username=seeded["mgr_deny"][2], tenant_id=ta.tenant_id)
                no_perm_tok = _login_tenant(client, username=seeded["no_perm"][2], tenant_id=ta.tenant_id)

                # 2a) 调岗后：原部门经理(mgr_s1)仍可下钻 E101（固化姓名「王旧名」+ hide 手机），但下钻 E201 -> 404
                r_s1_e101 = client.get(
                    f"/api/v1/tenant/assessments/results/{e101_result_id}",
                    headers=_auth(mgr_s1_tok),
                )
                assert r_s1_e101.status_code == 200, r_s1_e101.text
                assert r_s1_e101.json()["employee_name"] == "王旧名"
                assert r_s1_e101.json()["employee_phone"] is None
                assert r_s1_e101.json()["employee_phone_level"] == "hide"

                r_s1_e201 = client.get(
                    f"/api/v1/tenant/assessments/results/{e201_result_id}",
                    headers=_auth(mgr_s1_tok),
                )
                assert r_s1_e201.status_code == 404
                assert r_s1_e201.json()["code"] == ErrorCode.NOT_FOUND

                # 2b) 调岗后：新部门经理(mgr_s2)不能下钻 E101 的调岗前历史结果 -> 404！但可下钻 E201（mask 手机）
                r_s2_e101 = client.get(
                    f"/api/v1/tenant/assessments/results/{e101_result_id}",
                    headers=_auth(mgr_s2_tok),
                )
                assert r_s2_e101.status_code == 404
                assert r_s2_e101.json()["code"] == ErrorCode.NOT_FOUND

                r_s2_e201 = client.get(
                    f"/api/v1/tenant/assessments/results/{e201_result_id}",
                    headers=_auth(mgr_s2_tok),
                )
                assert r_s2_e201.status_code == 200, r_s2_e201.text
                assert r_s2_e201.json()["employee_phone"] == "138****0201"
                assert r_s2_e201.json()["employee_phone_level"] == "mask"

                # 2c) 华东总监：下钻 E101(plain) 写 detail 审计；E201(mask) 不写审计；E301(范围外) -> 404
                r_east_e101 = client.get(
                    f"/api/v1/tenant/assessments/results/{e101_result_id}",
                    headers=_auth(mgr_east_tok),
                )
                assert r_east_e101.status_code == 200, r_east_e101.text
                assert r_east_e101.json()["employee_phone"] == "13800130101"
                assert r_east_e101.json()["employee_phone_level"] == "plain"

                r_east_e201 = client.get(
                    f"/api/v1/tenant/assessments/results/{e201_result_id}",
                    headers=_auth(mgr_east_tok),
                )
                assert r_east_e201.status_code == 200
                assert r_east_e201.json()["employee_phone"] == "138****0201"
                assert r_east_e201.json()["employee_phone_level"] == "mask"

                r_east_e301 = client.get(
                    f"/api/v1/tenant/assessments/results/{e301_result_id}",
                    headers=_auth(mgr_east_tok),
                )
                assert r_east_e301.status_code == 404
                assert r_east_e301.json()["code"] == ErrorCode.NOT_FOUND

                # 2d) 同域拒绝优先（mgr_deny 在 sales_2 被拒绝）-> 404；不存在 ID -> 404；无权限 -> 403
                r_deny_e201 = client.get(
                    f"/api/v1/tenant/assessments/results/{e201_result_id}",
                    headers=_auth(mgr_deny_tok),
                )
                assert r_deny_e201.status_code == 404
                assert r_deny_e201.json()["code"] == ErrorCode.NOT_FOUND

                r_missing = client.get(
                    f"/api/v1/tenant/assessments/results/{uuid4()}",
                    headers=admin_headers,
                )
                assert r_missing.status_code == 404
                assert r_missing.json()["code"] == ErrorCode.NOT_FOUND

                r_no_perm = client.get(
                    f"/api/v1/tenant/assessments/results/{e101_result_id}",
                    headers=_auth(no_perm_tok),
                )
                assert r_no_perm.status_code == 403
                assert r_no_perm.json()["code"] == ErrorCode.PERMISSION_DENIED

                # === 3) 校验数据访问审计（仅 plain 查看触发，mask / hide 零写入） ===
                async def _load_sensitive_audits(emp_id: UUID) -> list[TenantAuditEvent]:
                    p_eng = create_platform_engine(p_url)
                    p_fac = create_platform_session_factory(p_eng)
                    pool = TenantEnginePool()
                    try:
                        async with (
                            p_fac() as p_s,
                            open_tenant_session(ta.tenant_id, platform_session=p_s, engine_pool=pool) as t_s,
                        ):
                            return list(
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
                    finally:
                        await pool.dispose_all()
                        await p_eng.dispose()

                east_audits = asyncio.run(_load_sensitive_audits(seeded["mgr_east"][0]))
                assert len(east_audits) == 1
                assert east_audits[0].detail["view"] == "detail"
                assert east_audits[0].target_id == str(seeded["e101"][0])
                assert asyncio.run(_load_sensitive_audits(seeded["mgr_s1"][0])) == []
                assert asyncio.run(_load_sensitive_audits(seeded["mgr_s2"][0])) == []

                # === 4) 跨租户 404 隔离 ===
                r_cross = client.get(
                    f"/api/v1/tenant/assessments/results/{e101_result_id}",
                    headers=_auth(tb_admin_tok),
                )
                assert r_cross.status_code == 404
                assert r_cross.json()["code"] == ErrorCode.NOT_FOUND
                assert "王旧名" not in r_cross.text
                assert "sales_dd_test" not in r_cross.text

                # === 5) 供 #218 复用的内部服务接缝：include_sensitive_fields=False 且保持数据范围校验 ===
                from app.auth.authorization import TenantContext, TenantGrants
                from app.core.errors import AppError

                async def _verify_reusable_seam() -> None:
                    p_eng = create_platform_engine(p_url)
                    p_fac = create_platform_session_factory(p_eng)
                    pool = TenantEnginePool()
                    try:
                        async with (
                            p_fac() as p_s,
                            open_tenant_session(ta.tenant_id, platform_session=p_s, engine_pool=pool) as t_s,
                            t_s.begin(),
                        ):
                            await t_s.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
                            plan_perms = frozenset({ASSESSMENT_RESULT_READ})
                            east_ctx = TenantContext(
                                tenant_id=ta.tenant_id,
                                tenant_code=ta.code,
                                tenant_name=ta.code,
                                account_id=seeded["mgr_east"][1],
                                employee_id=seeded["mgr_east"][0],
                                session_id=uuid4(),
                                session_version=1,
                                plan_permissions=plan_perms,
                                request_id="test-drilldown-seam",
                                grants=TenantGrants.empty(
                                    employee_id=seeded["mgr_east"][0],
                                    plan_permissions=plan_perms,
                                ),
                            )
                            detail_no_pii = await load_scoped_assessment_result_detail(
                                east_ctx,
                                t_s,
                                result_id=UUID(e101_result_id),
                                platform_session=p_s,
                                include_sensitive_fields=False,
                            )
                            assert detail_no_pii.employee_phone is None
                            assert detail_no_pii.employee_phone_level is FieldPolicyLevel.HIDE
                            assert len(detail_no_pii.metrics) == 3

                            with pytest.raises(AppError) as exc_info:
                                await load_scoped_assessment_result_detail(
                                    east_ctx,
                                    t_s,
                                    result_id=UUID(e301_result_id),
                                    platform_session=p_s,
                                    include_sensitive_fields=False,
                                )
                            assert exc_info.value.code is ErrorCode.NOT_FOUND
                    finally:
                        await pool.dispose_all()
                        await p_eng.dispose()

                asyncio.run(_verify_reusable_seam())
        finally:
            asyncio.run(cleanup_golden_sample(sample))
