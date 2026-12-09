"""方案级取数配置与只读取数预览集成测试（真实 PG 18 只读业务库，#212）。

覆盖：
1. 取数配置查询、保存、更新、乐观锁冲突与租户操作审计记录；
2. 权限与对象级编辑权边界（仅 assessment:scheme:manage + 编辑权可改；只读协作者拒绝；
   无 manage 权限禁止覆盖 SQL 预览；跨租户隔离）；
3. 只读 SQL 校验拦截（非只读 DML/DDL、多语句、美元引号、未知命名参数）；
4. 真实只读业务 PG 库取数预览：成功（含 $effective_month 绑定、行数截断、列清单）、
   缺少工号列、缺少已发布公式必填列、访问非白名单表被拒、超时中断。
"""

from __future__ import annotations

import asyncio
import json
import secrets
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from app.auth.guard import get_clock
from app.auth.permissions import (
    ASSESSMENT_SCHEME_MANAGE,
    ASSESSMENT_SCHEME_READ,
)
from app.auth.tenant_audit import TenantAuditAction
from app.core.errors import ErrorCode
from app.core.secret_box import generate_encryption_key
from app.core.settings import AppEnv, Settings
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.tenant.assessments import AssessmentFormulaVersion, AssessmentFormulaVersionStatus
from app.db.tenant.audit import TenantAuditEvent
from app.db.tenant.employees import Employee
from app.engine.formulas import FormulaDefinition
from app.main import create_app
from app.modules.assessments.diff import compute_definition_hash
from app.tenancy import TenantEnginePool, open_tenant_session
from tests.conftest import TEST_STORAGE_ROOT, temporary_platform_database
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


def _make_settings(p_url: str, signing_key: str, enc_key: str) -> Settings:
    return Settings(
        platform_database_url=SecretStr(p_url),
        token_signing_key=SecretStr(signing_key),
        config_encryption_key=SecretStr(enc_key),
        app_env=AppEnv.TEST,
        file_storage_root=TEST_STORAGE_ROOT,
    )


@contextmanager
def _temporary_readonly_biz_pg(
    admin_url_raw: str,
    *,
    db_name: str,
    init_sql: list[str],
) -> Generator[tuple[str, int, str, str, str]]:
    """在真实 PostgreSQL 18 上创建独立业务库及只读账号，退出时自动清理。"""
    admin_url = make_url(admin_url_raw)
    host = admin_url.host or "127.0.0.1"
    port = int(admin_url.port or 5432)
    ro_user = f"fetch_ro_{uuid4().hex[:10]}"
    ro_password = f"FetchRoPass#{uuid4().hex[:12]}"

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


async def _seed_published_formula_version(
    platform_url: str,
    *,
    tenant_id: UUID,
    scheme_id: UUID,
    creator_account_id: UUID,
    formula: FormulaDefinition,
    now: datetime,
) -> UUID:
    """直接写入一条已发布公式版本，用于验证取数预览对已发布公式必填输入列的检查。"""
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


async def _list_fetch_config_audits(
    platform_url: str,
    *,
    tenant_id: UUID,
    scheme_id: UUID,
) -> list[dict[str, Any]]:
    p_engine = create_platform_engine(platform_url)
    p_factory = create_platform_session_factory(p_engine)
    pool = TenantEnginePool()
    try:
        async with (
            p_factory() as p_sess,
            open_tenant_session(tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
        ):
            rows = list(
                (
                    await t_sess.execute(
                        select(TenantAuditEvent)
                        .where(
                            TenantAuditEvent.action == TenantAuditAction.ASSESSMENT_SCHEME_FETCH_CONFIG_UPDATED.value,
                            TenantAuditEvent.target_id == str(scheme_id),
                        )
                        .order_by(TenantAuditEvent.occurred_at.asc())
                    )
                )
                .scalars()
                .all()
            )
            return [{"action": r.action, "outcome": r.outcome, "detail": dict(r.detail)} for r in rows]
    finally:
        await pool.dispose_all()
        await p_engine.dispose()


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


def test_assessment_scheme_fetch_config_and_readonly_pg_preview_e2e(platform_admin_url: str) -> None:
    """端到端验证方案取数配置保存/更新/审计/权限与对象级隔离，以及真实只读业务库预览（成功、缺列、非法 SQL、超时）。"""
    now = datetime(2026, 12, 12, 10, 0, 0, tzinfo=UTC)
    enc_key = generate_encryption_key()
    biz_db_name = f"biz_fetch_{uuid4().hex[:8]}"
    biz_init_sql = [
        """
        CREATE TABLE monthly_sales (
            employee_no VARCHAR(32) NOT NULL,
            department_code VARCHAR(32) NOT NULL,
            effective_month VARCHAR(7) NOT NULL,
            sales_actual DOUBLE PRECISION NOT NULL,
            sales_target DOUBLE PRECISION NOT NULL,
            bonus_points DOUBLE PRECISION NOT NULL
        )
        """,
        """
        CREATE TABLE monthly_collections (
            employee_no VARCHAR(32) NOT NULL,
            effective_month VARCHAR(7) NOT NULL,
            collected_amount DOUBLE PRECISION NOT NULL,
            billed_amount DOUBLE PRECISION NOT NULL
        )
        """,
        """
        CREATE TABLE non_allowlisted_secret (
            id INT PRIMARY KEY,
            secret_note VARCHAR(64) NOT NULL
        )
        """,
        """
        INSERT INTO monthly_sales VALUES
            ('E101', 'SALES_NORTH', '2026-10', 125000, 100000, 5),
            ('E102', 'SALES_NORTH', '2026-10', 145000, 100000, 10),
            ('E103', 'SALES_NORTH', '2026-10', 90000, 100000, 0),
            ('E201', 'SALES_SOUTH', '2026-10', 125000, 100000, 5),
            ('E101', 'SALES_NORTH', '2026-11', 160000, 100000, 12)
        """,
        """
        INSERT INTO monthly_collections VALUES
            ('E101', '2026-10', 96000, 100000),
            ('E102', '2026-10', 90000, 100000),
            ('E103', '2026-10', 95000, 100000),
            ('E201', '2026-10', 98000, 100000),
            ('E101', '2026-11', 150000, 150000)
        """,
        "INSERT INTO non_allowlisted_secret VALUES (1, 'secret')",
    ]

    full_fetch_sql = """
        SELECT
            s.employee_no,
            s.department_code,
            s.sales_actual,
            s.sales_target,
            s.bonus_points,
            c.collected_amount,
            c.billed_amount
        FROM monthly_sales s
        JOIN monthly_collections c
          ON s.employee_no = c.employee_no AND s.effective_month = c.effective_month
        WHERE s.effective_month = $effective_month
        ORDER BY s.employee_no ASC
    """.strip()

    formula = FormulaDefinition.model_validate(json.loads((GOLDEN_OCT_DIR / "formula.json").read_text("utf-8")))

    with (
        temporary_platform_database(platform_admin_url) as (_platform_db_name, p_url),
        _temporary_readonly_biz_pg(platform_admin_url, db_name=biz_db_name, init_sql=biz_init_sql) as (
            biz_host,
            biz_port,
            _biz_db,
            biz_user,
            biz_pass,
        ),
    ):
        sample = asyncio.run(build_golden_sample(p_url))
        settings = _make_settings(p_url, secrets.token_hex(32), enc_key)
        app = create_app(settings=settings)
        app.dependency_overrides[get_clock] = lambda: lambda: now
        tenant_a = sample.tenants["A"]
        tenant_b = sample.tenants["B"]

        try:
            with TestClient(app, base_url="https://testserver") as client:
                tok_admin_a = _login_tenant(
                    client,
                    username=tenant_a.initial_admin_username,
                    tenant_id=tenant_a.tenant_id,
                )
                tok_admin_b = _login_tenant(
                    client,
                    username=tenant_b.initial_admin_username,
                    tenant_id=tenant_b.tenant_id,
                )

                # 1. 创建真实只读业务数据源
                r_ds = client.post(
                    "/api/v1/tenant/data-sources",
                    headers=_auth(tok_admin_a),
                    json={
                        "code": "sales_biz_dw",
                        "name": "销售业绩只读库",
                        "db_kind": "postgresql",
                        "host": biz_host,
                        "port": biz_port,
                        "database_name": biz_db_name,
                        "schema_name": "public",
                        "username": biz_user,
                        "password": biz_pass,
                        "ssl_mode": "disable",
                        "allowed_tables": ["monthly_sales", "monthly_collections"],
                    },
                )
                assert r_ds.status_code == 201, r_ds.text
                ds_id = r_ds.json()["id"]

                # 2. 创建归属华东大区的考核方案（绑定默认数据源）
                dept_east_id = str(tenant_a.departments["east"])
                dept_finance_id = str(tenant_a.departments["finance"])
                r_scheme = client.post(
                    "/api/v1/tenant/assessments/schemes",
                    headers=_auth(tok_admin_a),
                    json={
                        "code": "sales_fetch_demo",
                        "name": "销售月度取数方案",
                        "department_id": dept_east_id,
                        "default_data_source_id": ds_id,
                    },
                )
                assert r_scheme.status_code == 201, r_scheme.text
                scheme_id = r_scheme.json()["id"]
                assert r_scheme.json()["version"] == 1

                # 3. 初始查询取数配置：未配置，默认数据源回退到 scheme.default_data_source_id
                r_cfg0 = client.get(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/fetch-config",
                    headers=_auth(tok_admin_a),
                )
                assert r_cfg0.status_code == 200, r_cfg0.text
                cfg0 = r_cfg0.json()
                assert cfg0["configured"] is False
                assert cfg0["data_source_id"] is None
                assert cfg0["effective_data_source_id"] == ds_id
                assert cfg0["month_parameter_name"] == "$effective_month"
                assert cfg0["scheme_version"] == 1
                assert cfg0["can_edit"] is True
                assert cfg0["key_column"] == "employee_no"

                # 未配置时直接预览 -> 422 fetch_config_not_configured
                r_prev_unconf = client.post(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/fetch-preview",
                    headers=_auth(tok_admin_a),
                    json={"effective_month": "2026-10"},
                )
                assert r_prev_unconf.status_code == 422, r_prev_unconf.text
                assert r_prev_unconf.json()["code"] == ErrorCode.VALIDATION_FAILED
                assert r_prev_unconf.json()["detail"]["reason"] == "fetch_config_not_configured"

                # 4. 保存时拦截非只读 SQL、多语句 SQL、美元引号与未知参数
                for bad_sql in (
                    "DELETE FROM monthly_sales WHERE effective_month = $effective_month",
                    "UPDATE monthly_sales SET sales_actual = 0",
                    "SELECT employee_no FROM monthly_sales; DROP TABLE monthly_sales",
                    "SELECT $$bad$$ AS employee_no",
                    "SELECT employee_no FROM monthly_sales WHERE effective_month = $assessment_month",
                ):
                    r_bad = client.put(
                        f"/api/v1/tenant/assessments/schemes/{scheme_id}/fetch-config",
                        headers=_auth(tok_admin_a),
                        json={
                            "expected_version": 1,
                            "data_source_id": ds_id,
                            "fetch_sql": bad_sql,
                        },
                    )
                    assert r_bad.status_code == 422, f"bad_sql={bad_sql}: {r_bad.text}"
                    assert r_bad.json()["code"] == ErrorCode.VALIDATION_FAILED
                    assert any(f["loc"] == ["body", "fetch_sql"] for f in r_bad.json()["detail"]["fields"])

                # 5. 保存合法取数配置 -> 200，version 递增至 2，写租户审计
                r_save1 = client.put(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/fetch-config",
                    headers=_auth(tok_admin_a),
                    json={
                        "expected_version": 1,
                        "data_source_id": ds_id,
                        "fetch_sql": full_fetch_sql,
                    },
                )
                assert r_save1.status_code == 200, r_save1.text
                saved1 = r_save1.json()
                assert saved1["configured"] is True
                assert saved1["data_source_id"] == ds_id
                assert saved1["data_source_code"] == "sales_biz_dw"
                assert saved1["scheme_version"] == 2
                assert saved1["updated_at"] is not None

                audits = asyncio.run(
                    _list_fetch_config_audits(p_url, tenant_id=tenant_a.tenant_id, scheme_id=UUID(scheme_id))
                )
                assert len(audits) == 1
                assert audits[0]["action"] == TenantAuditAction.ASSESSMENT_SCHEME_FETCH_CONFIG_UPDATED.value
                assert audits[0]["detail"]["data_source_code"] == "sales_biz_dw"
                assert len(str(audits[0]["detail"]["fetch_sql_sha256"])) == 64

                # 乐观锁冲突：用旧版本 expected_version=1 再次保存 -> 409 OBJECT_VERSION_CONFLICT
                r_conflict = client.put(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/fetch-config",
                    headers=_auth(tok_admin_a),
                    json={
                        "expected_version": 1,
                        "data_source_id": ds_id,
                        "fetch_sql": full_fetch_sql,
                    },
                )
                assert r_conflict.status_code == 409, r_conflict.text
                assert r_conflict.json()["code"] == ErrorCode.OBJECT_VERSION_CONFLICT
                assert r_conflict.json()["detail"]["current_version"] == 2

                # 6. 真实业务库预览成功（验证 $effective_month 过滤、行数上限与截断标记）
                r_prev_ok = client.post(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/fetch-preview",
                    headers=_auth(tok_admin_a),
                    json={"effective_month": "2026-10", "limit": 2, "timeout_seconds": 10},
                )
                assert r_prev_ok.status_code == 200, r_prev_ok.text
                prev_ok = r_prev_ok.json()
                assert prev_ok["effective_month"] == "2026-10"
                assert [c["name"] for c in prev_ok["columns"]] == [
                    "employee_no",
                    "department_code",
                    "sales_actual",
                    "sales_target",
                    "bonus_points",
                    "collected_amount",
                    "billed_amount",
                ]
                assert prev_ok["returned_row_count"] == 2
                assert prev_ok["limit"] == 2
                assert prev_ok["truncated"] is True
                assert [r["employee_no"] for r in prev_ok["rows"]] == ["E101", "E102"]

                # 切换月份 2026-11 -> 仅返回 1 行且 truncated=False
                r_prev_nov = client.post(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/fetch-preview",
                    headers=_auth(tok_admin_a),
                    json={"effective_month": "2026-11", "limit": 10, "timeout_seconds": 10},
                )
                assert r_prev_nov.status_code == 200, r_prev_nov.text
                assert r_prev_nov.json()["returned_row_count"] == 1
                assert r_prev_nov.json()["truncated"] is False
                assert r_prev_nov.json()["rows"][0]["sales_actual"] == 160000.0

                # 7. 未发布公式时缺少工号列 -> 422 中文错误
                r_missing_key = client.post(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/fetch-preview",
                    headers=_auth(tok_admin_a),
                    json={
                        "effective_month": "2026-10",
                        "data_source_id": ds_id,
                        "fetch_sql": (
                            "SELECT department_code, sales_actual FROM monthly_sales "
                            "WHERE effective_month = $effective_month"
                        ),
                    },
                )
                assert r_missing_key.status_code == 422, r_missing_key.text
                assert r_missing_key.json()["detail"]["reason"] == "missing_required_columns"
                assert r_missing_key.json()["detail"]["missing_key_column"] is True
                assert "employee_no" in r_missing_key.json()["detail"]["missing_columns"]
                assert "工号" in r_missing_key.json()["message"]

                # 8. 写入已发布公式版本（2026-10 v1）后：缺列给出清晰中文错误，列齐全则通过并返回核验公式元数据
                published_ver_id = asyncio.run(
                    _seed_published_formula_version(
                        p_url,
                        tenant_id=tenant_a.tenant_id,
                        scheme_id=UUID(scheme_id),
                        creator_account_id=tenant_a.initial_admin_account_id,
                        formula=formula,
                        now=now,
                    )
                )
                r_missing_formula_cols = client.post(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/fetch-preview",
                    headers=_auth(tok_admin_a),
                    json={
                        "effective_month": "2026-10",
                        "data_source_id": ds_id,
                        "fetch_sql": (
                            "SELECT employee_no, department_code, sales_actual, sales_target, bonus_points "
                            "FROM monthly_sales WHERE effective_month = $effective_month"
                        ),
                    },
                )
                assert r_missing_formula_cols.status_code == 422, r_missing_formula_cols.text
                miss_body = r_missing_formula_cols.json()
                assert miss_body["code"] == ErrorCode.VALIDATION_FAILED
                assert miss_body["detail"]["reason"] == "missing_required_columns"
                assert set(miss_body["detail"]["missing_columns"]) == {"collected_amount", "billed_amount"}
                assert "collected_amount" in miss_body["message"]
                assert "billed_amount" in miss_body["message"]

                r_prev_with_formula = client.post(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/fetch-preview",
                    headers=_auth(tok_admin_a),
                    json={"effective_month": "2026-10", "limit": 10, "timeout_seconds": 10},
                )
                assert r_prev_with_formula.status_code == 200, r_prev_with_formula.text
                assert r_prev_with_formula.json()["checked_formula_version_id"] == str(published_ver_id)
                assert r_prev_with_formula.json()["checked_formula_effective_month"] == "2026-10"
                assert "collected_amount" in r_prev_with_formula.json()["required_columns"]

                # 9. 访问未加入白名单的业务表被拒绝
                r_non_allow = client.post(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/fetch-preview",
                    headers=_auth(tok_admin_a),
                    json={
                        "effective_month": "2026-10",
                        "data_source_id": ds_id,
                        "fetch_sql": "SELECT id AS employee_no FROM non_allowlisted_secret",
                    },
                )
                assert r_non_allow.status_code == 422, r_non_allow.text
                assert r_non_allow.json()["detail"]["reason"] == "fetch_query_failed"

                # 10. 超时处理：真实 PG 业务库表 + 高开销聚合触发 1 秒超时中断
                r_timeout = client.post(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/fetch-preview",
                    headers=_auth(tok_admin_a),
                    json={
                        "effective_month": "2026-10",
                        "data_source_id": ds_id,
                        "fetch_sql": (
                            "SELECT s.employee_no, COUNT(*) AS cnt "
                            "FROM monthly_sales s "
                            "CROSS JOIN range(1000000000) r "
                            "WHERE s.effective_month = $effective_month "
                            "GROUP BY s.employee_no"
                        ),
                        "limit": 10,
                        "timeout_seconds": 1,
                    },
                )
                assert r_timeout.status_code == 422, r_timeout.text
                assert r_timeout.json()["code"] == ErrorCode.VALIDATION_FAILED
                assert r_timeout.json()["detail"]["reason"] == "fetch_query_timeout"
                assert "超时" in r_timeout.json()["message"]

                # 11. 权限与对象级编辑权边界校验
                reader_acc = sample.accounts["李华"]
                reader_emp_id = str(reader_acc.employee_ids_by_tenant["A"])
                fin_mgr_acc = sample.accounts["赵磊"]
                fin_mgr_emp_id = str(fin_mgr_acc.employee_ids_by_tenant["A"])
                _create_role_and_assign(
                    client,
                    admin_token=tok_admin_a,
                    role_code="scheme_reader_only",
                    role_name="考核方案只读员",
                    permission_codes=[ASSESSMENT_SCHEME_READ],
                    data_scope={"type": "department"},
                    employee_id=reader_emp_id,
                    assign_department_id=dept_east_id,
                )
                _create_role_and_assign(
                    client,
                    admin_token=tok_admin_a,
                    role_code="finance_scheme_mgr",
                    role_name="财务部考核方案经理",
                    permission_codes=[ASSESSMENT_SCHEME_READ, ASSESSMENT_SCHEME_MANAGE],
                    data_scope={"type": "department"},
                    employee_id=fin_mgr_emp_id,
                    assign_department_id=dept_finance_id,
                )

                # 新方案协作者清单版本号从 1 开始
                r_collab_init = client.get(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/collaborators",
                    headers=_auth(tok_admin_a),
                )
                assert r_collab_init.status_code == 200, r_collab_init.text
                assert r_collab_init.json()["collaborators_version"] == 1

                # 将 reader_acc（edit 协作者，无 manage 权限）与
                # fin_mgr_acc（read 协作者，有财务部 manage 权限）加入协作者
                r_collab_ro = client.put(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/collaborators",
                    headers=_auth(tok_admin_a),
                    json={
                        "expected_collaborators_version": 1,
                        "grants": [
                            {
                                "grantee_type": "employee",
                                "grantee_id": reader_emp_id,
                                "access_level": "edit",
                            },
                            {
                                "grantee_type": "employee",
                                "grantee_id": fin_mgr_emp_id,
                                "access_level": "read",
                            },
                        ],
                    },
                )
                assert r_collab_ro.status_code == 200, r_collab_ro.text
                assert r_collab_ro.json()["collaborators_version"] == 2

                tok_reader = _login_tenant(client, username=reader_acc.username, tenant_id=tenant_a.tenant_id)
                tok_fin_mgr = _login_tenant(client, username=fin_mgr_acc.username, tenant_id=tenant_a.tenant_id)

                # reader_acc 有对象级 edit 但无 assessment:scheme:manage：
                # can_edit=False、PUT 被拒 403、临时 SQL 覆盖预览与预览已保存配置均被拒 403
                # （预览返回业务库原始员工行数据，门槛与修改取数配置相同）
                r_reader_cfg = client.get(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/fetch-config",
                    headers=_auth(tok_reader),
                )
                assert r_reader_cfg.status_code == 200, r_reader_cfg.text
                assert r_reader_cfg.json()["can_edit"] is False

                r_reader_put = client.put(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/fetch-config",
                    headers=_auth(tok_reader),
                    json={"expected_version": 2, "data_source_id": ds_id, "fetch_sql": full_fetch_sql},
                )
                assert r_reader_put.status_code == 403, r_reader_put.text

                r_reader_override = client.post(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/fetch-preview",
                    headers=_auth(tok_reader),
                    json={"effective_month": "2026-10", "fetch_sql": full_fetch_sql},
                )
                assert r_reader_override.status_code == 403, r_reader_override.text

                r_reader_saved_prev = client.post(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/fetch-preview",
                    headers=_auth(tok_reader),
                    json={"effective_month": "2026-10", "limit": 5},
                )
                assert r_reader_saved_prev.status_code == 403, r_reader_saved_prev.text

                # fin_mgr_acc 有 assessment:scheme:manage（财务部），但对华东方案仅为 read 协作者 -> PUT 必须 403
                r_fin_cfg = client.get(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/fetch-config",
                    headers=_auth(tok_fin_mgr),
                )
                assert r_fin_cfg.status_code == 200, r_fin_cfg.text
                assert r_fin_cfg.json()["can_edit"] is False

                r_fin_put_ro = client.put(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/fetch-config",
                    headers=_auth(tok_fin_mgr),
                    json={"expected_version": 2, "data_source_id": ds_id, "fetch_sql": full_fetch_sql},
                )
                assert r_fin_put_ro.status_code == 403, r_fin_put_ro.text

                # 升级 fin_mgr_acc 为 edit 协作者后，可修改取数配置并再记一条审计
                r_collab_edit = client.put(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/collaborators",
                    headers=_auth(tok_admin_a),
                    json={
                        "expected_collaborators_version": 2,
                        "grants": [
                            {
                                "grantee_type": "employee",
                                "grantee_id": fin_mgr_emp_id,
                                "access_level": "edit",
                            }
                        ],
                    },
                )
                assert r_collab_edit.status_code == 200, r_collab_edit.text
                assert r_collab_edit.json()["collaborators_version"] == 3

                # 基于过期版本（2）的整表替换被拒 409，协作者清单与版本号保持不变（防并发覆盖）
                r_collab_stale = client.put(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/collaborators",
                    headers=_auth(tok_admin_a),
                    json={"expected_collaborators_version": 2, "grants": []},
                )
                assert r_collab_stale.status_code == 409, r_collab_stale.text
                assert r_collab_stale.json()["code"] == "OBJECT_VERSION_CONFLICT"
                assert r_collab_stale.json()["detail"] == {"current_version": 3}
                r_collab_after_stale = client.get(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/collaborators",
                    headers=_auth(tok_admin_a),
                )
                assert r_collab_after_stale.json()["collaborators_version"] == 3
                assert [g["grantee_id"] for g in r_collab_after_stale.json()["grants"]] == [fin_mgr_emp_id]

                # 缺少版本号的请求按契约校验失败
                r_collab_missing = client.put(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/collaborators",
                    headers=_auth(tok_admin_a),
                    json={"grants": []},
                )
                assert r_collab_missing.status_code == 422, r_collab_missing.text

                r_fin_put_ok = client.put(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/fetch-config",
                    headers=_auth(tok_fin_mgr),
                    json={
                        "expected_version": 2,
                        "data_source_id": ds_id,
                        "fetch_sql": f"{full_fetch_sql}\n-- updated by finance collaborator",
                    },
                )
                assert r_fin_put_ok.status_code == 200, r_fin_put_ok.text
                assert r_fin_put_ok.json()["scheme_version"] == 3

                audits_after = asyncio.run(
                    _list_fetch_config_audits(p_url, tenant_id=tenant_a.tenant_id, scheme_id=UUID(scheme_id))
                )
                assert len(audits_after) == 2

                # 12. 跨租户隔离：租户 B 管理员访问租户 A 方案的取数配置与预览一律返回 404
                r_b_get = client.get(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/fetch-config",
                    headers=_auth(tok_admin_b),
                )
                assert r_b_get.status_code == 404, r_b_get.text

                r_b_put = client.put(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/fetch-config",
                    headers=_auth(tok_admin_b),
                    json={"expected_version": 3, "data_source_id": ds_id, "fetch_sql": full_fetch_sql},
                )
                assert r_b_put.status_code == 404, r_b_put.text

                r_b_prev = client.post(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/fetch-preview",
                    headers=_auth(tok_admin_b),
                    json={"effective_month": "2026-10"},
                )
                assert r_b_prev.status_code == 404, r_b_prev.text
        finally:
            asyncio.run(cleanup_golden_sample(sample))
