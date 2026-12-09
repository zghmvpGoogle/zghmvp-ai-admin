"""月度考核结果正式导出、水印、异步任务中心与下载逐行对称复核集成测试（真实 PG 18，#216）。

覆盖：
1. 权限码与服务账号红线：仅持 assessment:result:read 无 assessment:result:export 返 403 PERMISSION_DENIED；
   读与导出在不同部门域（无交集）返 403；服务账号硬禁区禁止授予 assessment:result:export；
2. 数据范围与调岗固化隔离：范围外行剔除；员工调岗（sales_1 -> sales_2）且改名后，原部门经理仍可导出调岗前
   月份该员工结果（固化部门 sales_1），新部门经理导出不包含该员工；
3. 逐域字段策略：同份导出文件内 sales_1 明文、sales_2 脱敏，以及仅 hide 角色导出单元格为空字符串；
4. 水印、授权快照与筛选一致：校验 oddHeader / oddFooter / 首行水印、表头与单元格数据、ExportSnapshotRow
   的 object_id / domain_id / field_levels，支持 current_page 与 all_filtered 两种范围及 0 行 empty；
5. 超同步上限转异步：命中 export.sync_max_rows 返回 202 queued，经租户发件箱投递 Procrastinate 异步执行，
   任务中心可见 kind=assessments.export_results 且完成后可下载，技术失败后可经 retry 接口手动重试；
6. 下载逐行对称复核（ADR 0004）：生成后撤销 assessment:result:export、撤销 assessment:result:read、
   收窄部门范围或收窄手机号字段策略（plain -> mask）均拒绝下载并返回 409 EXPORT_STALE；
7. 跨租户隔离：租户 B 管理员凭租户 A 的 export_id 查询/下载/重试一律返回 404 NOT_FOUND。
"""

from __future__ import annotations

import asyncio
import io
import secrets
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from pydantic import SecretStr
from sqlalchemy import select, update

import app.modules.exports.service as exports_service
from app.auth.field_policy import FIELD_EMPLOYEE_PHONE, FieldPolicyLevel
from app.auth.guard import get_clock
from app.auth.permissions import ASSESSMENT_RESULT_EXPORT, ASSESSMENT_RESULT_READ
from app.auth.service_keys import is_service_account_forbidden_permission
from app.core.errors import ErrorCode
from app.core.secret_box import SecretBox, generate_encryption_key
from app.core.settings import AppEnv, Settings
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.tenant.assessments import (
    AssessmentFormulaVersion,
    AssessmentFormulaVersionStatus,
    AssessmentResult,
    AssessmentRunBatch,
    AssessmentRunBatchStatus,
    AssessmentScheme,
    AssessmentSchemeStatus,
)
from app.db.tenant.employees import Employee
from app.db.tenant.exports import ExportSnapshotRow
from app.db.tenant.rbac import EmployeeDenyRule, PolicyVersion, TenantDataScopeType, TenantDenyRuleType
from app.engine.formulas import FormulaDefinition
from app.main import create_app
from app.modules.assessments.diff import compute_definition_hash
from app.tasks.app import import_task_modules
from app.tasks.outbox_relay import relay_tenant_outbox
from app.tasks.worker import drain_queued_tasks_once
from app.tenancy import TenantEnginePool, dispose_all_tenant_engines, open_tenant_session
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


def _parse_xlsx(raw_bytes: bytes) -> tuple[str, str, str, list[str], list[list[str]]]:
    wb = load_workbook(io.BytesIO(raw_bytes), data_only=False)
    ws = wb.active
    assert ws is not None
    header_wm = str(ws.oddHeader.center.text or "")
    footer_wm = str(ws.oddFooter.center.text or "")
    row1_wm = str(ws.cell(row=1, column=1).value or "")
    col_headers = [str(ws.cell(row=2, column=c).value or "") for c in range(1, ws.max_column + 1)]
    data_rows: list[list[str]] = []
    for r in range(3, ws.max_row + 1):
        vals = [
            "" if ws.cell(row=r, column=c).value is None else str(ws.cell(row=r, column=c).value)
            for c in range(1, ws.max_column + 1)
        ]
        if any(vals):
            data_rows.append(vals)
    return header_wm, footer_wm, row1_wm, col_headers, data_rows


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
) -> tuple[str, str]:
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
    assignment_id = str(r_assign.json()["assignment_id"])
    return role_id, assignment_id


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


async def _seed_assessment_results_fixture(
    platform_url: str,
    *,
    tenant_id: UUID,
    admin_employee_id: UUID,
    root_dept_id: UUID,
    sales_1_dept_id: UUID,
    sales_2_dept_id: UUID,
    finance_dept_id: UUID,
    r1_emp_id: UUID,
    r2_emp_id: UUID,
    r3_emp_id: UUID,
    now: datetime,
) -> dict[str, UUID]:
    """写入方案、已发布公式、2026-10 当前生效批次及 R1(sales_1) / R2(sales_2) / R3(finance) 三条考核结果。"""
    formula = FormulaDefinition.model_validate_json((GOLDEN_OCT_DIR / "formula.json").read_text(encoding="utf-8"))
    formula_dict = formula.model_dump(mode="json")
    def_hash = compute_definition_hash(formula)

    scheme_id = uuid4()
    version_id = uuid4()
    batch_id = uuid4()
    res_r1_id = uuid4()
    res_r2_id = uuid4()
    res_r3_id = uuid4()

    p_eng = create_platform_engine(platform_url)
    p_fac = create_platform_session_factory(p_eng)
    pool = TenantEnginePool()
    try:
        async with (
            p_fac() as p_s,
            open_tenant_session(tenant_id, platform_session=p_s, engine_pool=pool) as t_s,
            t_s.begin(),
        ):
            t_s.add(
                AssessmentScheme(
                    id=scheme_id,
                    code="sales_export_test",
                    name="销售月度导出测试方案",
                    description="导出集成测试专用方案",
                    department_id=root_dept_id,
                    status=AssessmentSchemeStatus.ACTIVE.value,
                    owner_employee_id=admin_employee_id,
                    created_at=now,
                    updated_at=now,
                )
            )
            await t_s.flush()
            t_s.add(
                AssessmentFormulaVersion(
                    id=version_id,
                    scheme_id=scheme_id,
                    effective_month="2026-10",
                    version_no=1,
                    status=AssessmentFormulaVersionStatus.PUBLISHED.value,
                    formula_definition=formula_dict,
                    definition_hash=def_hash,
                    published_at=now,
                    published_approval_id=uuid4(),
                    created_by_employee_id=admin_employee_id,
                    created_at=now,
                    updated_at=now,
                )
            )
            await t_s.flush()
            t_s.add(
                AssessmentRunBatch(
                    id=batch_id,
                    scheme_id=scheme_id,
                    assessment_month="2026-10",
                    formula_version_id=version_id,
                    status=AssessmentRunBatchStatus.SUCCEEDED.value,
                    is_current=True,
                    fetch_config_snapshot={"data_source_id": str(uuid4()), "fetch_sql": "SELECT 1"},
                    input_row_count=3,
                    initiated_by_employee_id=admin_employee_id,
                    task_business_op_id=uuid4(),
                    started_at=now,
                    completed_at=now,
                    created_at=now,
                    updated_at=now,
                )
            )
            await t_s.flush()

            common_metrics = [
                {
                    "metric_code": "sales_achievement",
                    "metric_name": "销售额达成",
                    "raw_values": {},
                    "achievement_rate": None,
                    "unclamped_score": 95.0,
                    "final_metric_score": 95.0,
                    "weight": 0.6,
                    "weighted_score": 57.0,
                    "source_excerpt": None,
                    "steps": [],
                },
                {
                    "metric_code": "collection_rate",
                    "metric_name": "回款率",
                    "raw_values": {},
                    "achievement_rate": None,
                    "unclamped_score": 90.0,
                    "final_metric_score": 90.0,
                    "weight": 0.4,
                    "weighted_score": 36.0,
                    "source_excerpt": None,
                    "steps": [],
                },
            ]
            t_s.add_all(
                [
                    AssessmentResult(
                        id=res_r1_id,
                        batch_id=batch_id,
                        scheme_id=scheme_id,
                        assessment_month="2026-10",
                        formula_version_id=version_id,
                        employee_id=r1_emp_id,
                        employee_no="R1",
                        employee_name="员工甲一",
                        department_id=sales_1_dept_id,
                        department_name="销售一部",
                        total_score=Decimal("93.000000"),
                        rank=1,
                        department_rank=1,
                        metric_details=common_metrics,
                        created_at=now,
                    ),
                    AssessmentResult(
                        id=res_r2_id,
                        batch_id=batch_id,
                        scheme_id=scheme_id,
                        assessment_month="2026-10",
                        formula_version_id=version_id,
                        employee_id=r2_emp_id,
                        employee_no="R2",
                        employee_name="员工甲二",
                        department_id=sales_2_dept_id,
                        department_name="销售二部",
                        total_score=Decimal("86.500000"),
                        rank=2,
                        department_rank=1,
                        metric_details=common_metrics,
                        created_at=now,
                    ),
                    AssessmentResult(
                        id=res_r3_id,
                        batch_id=batch_id,
                        scheme_id=scheme_id,
                        assessment_month="2026-10",
                        formula_version_id=version_id,
                        employee_id=r3_emp_id,
                        employee_no="R3",
                        employee_name="员工甲三",
                        department_id=finance_dept_id,
                        department_name="财务部",
                        total_score=Decimal("78.000000"),
                        rank=3,
                        department_rank=1,
                        metric_details=common_metrics,
                        created_at=now,
                    ),
                ]
            )
    finally:
        await pool.dispose_all()
        await p_eng.dispose()

    return {
        "scheme_id": scheme_id,
        "version_id": version_id,
        "batch_id": batch_id,
        "res_r1_id": res_r1_id,
        "res_r2_id": res_r2_id,
        "res_r3_id": res_r3_id,
    }


def test_service_account_forbids_assessment_result_export() -> None:
    """服务账号硬权限天花板禁止授予考核结果导出权限码。"""
    assert is_service_account_forbidden_permission(ASSESSMENT_RESULT_EXPORT) is True
    assert is_service_account_forbidden_permission(ASSESSMENT_RESULT_READ) is False


def test_assessment_result_export_permissions_scope_transfer_field_policy_async_and_recheck(
    platform_admin_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """端到端覆盖无导出权拒绝、范围与调岗固化隔离、逐域字段策略、双范围导出、异步任务中心、下载逐行复核与跨租户隔离。"""
    now = datetime(2026, 12, 9, 10, 0, 0, tzinfo=UTC)
    enc_key = generate_encryption_key()
    storage_root = tmp_path / "assessment_export_storage"
    storage_root.mkdir(parents=True, exist_ok=True)

    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        settings = Settings(
            platform_database_url=SecretStr(p_url),
            token_signing_key=SecretStr(secrets.token_hex(32)),
            config_encryption_key=SecretStr(enc_key),
            app_env=AppEnv.TEST,
            file_storage_root=storage_root,
        )
        app = create_app(settings=settings)
        app.dependency_overrides[get_clock] = lambda: lambda: now

        ta = sample.tenants["A"]
        tb = sample.tenants["B"]

        root_dept = ta.departments["root"]
        sales_1_dept = ta.departments["sales_1"]
        sales_2_dept = ta.departments["sales_2"]
        finance_dept = ta.departments["finance"]

        r1_emp_id = ta.records["R1"]
        r2_emp_id = ta.records["R2"]
        r3_emp_id = ta.records["R3"]

        try:
            with TestClient(app, base_url="https://testserver") as client:
                tok_admin_a = _login_tenant(
                    client,
                    username=ta.initial_admin_username,
                    tenant_id=ta.tenant_id,
                )
                admin_a_headers = _auth(tok_admin_a)

                # 获取管理员员工编号
                me_resp = client.get("/api/v1/session/me", headers=admin_a_headers)
                assert me_resp.status_code == 200, me_resp.text
                admin_emp_id = UUID(me_resp.json()["employee"]["employee_id"])

                seeded = asyncio.run(
                    _seed_assessment_results_fixture(
                        p_url,
                        tenant_id=ta.tenant_id,
                        admin_employee_id=admin_emp_id,
                        root_dept_id=root_dept,
                        sales_1_dept_id=sales_1_dept,
                        sales_2_dept_id=sales_2_dept,
                        finance_dept_id=finance_dept,
                        r1_emp_id=r1_emp_id,
                        r2_emp_id=r2_emp_id,
                        r3_emp_id=r3_emp_id,
                        now=now,
                    )
                )

                # 读取 R1 / R2 的原始手机号用于后续精准断言
                async def _load_phones() -> tuple[str, str]:
                    p_eng = create_platform_engine(p_url)
                    p_fac = create_platform_session_factory(p_eng)
                    pool = TenantEnginePool()
                    try:
                        async with (
                            p_fac() as p_s,
                            open_tenant_session(ta.tenant_id, platform_session=p_s, engine_pool=pool) as t_s,
                        ):
                            rows = (
                                await t_s.execute(
                                    select(Employee.id, Employee.phone).where(Employee.id.in_([r1_emp_id, r2_emp_id]))
                                )
                            ).all()
                            phone_map = {eid: str(ph) for eid, ph in rows}
                            return phone_map[r1_emp_id], phone_map[r2_emp_id]
                    finally:
                        await pool.dispose_all()
                        await p_eng.dispose()

                r1_plain_phone, r2_plain_phone = asyncio.run(_load_phones())
                r2_masked_phone = f"{r2_plain_phone[:3]}****{r2_plain_phone[-4:]}"

                # ------------------------------------------------------------------
                # 1. 无导出权限（仅持 assessment:result:read）-> 403 PERMISSION_DENIED
                # ------------------------------------------------------------------
                # 使用李华账号授予只读角色
                zm_acc = sample.accounts["李华"]
                zm_emp_id = zm_acc.employee_ids_by_tenant["A"]
                _create_role_and_assign(
                    client,
                    admin_headers=admin_a_headers,
                    code="res_read_only",
                    name="考核结果只读",
                    permission_codes=[ASSESSMENT_RESULT_READ],
                    scope_type=TenantDataScopeType.DEPARTMENT,
                    scope_department_ids=[],
                    field_policies=[{"field_key": FIELD_EMPLOYEE_PHONE, "level": FieldPolicyLevel.PLAIN.value}],
                    employee_id=zm_emp_id,
                    assign_department_id=sales_1_dept,
                )
                tok_readonly = _login_tenant(client, username=zm_acc.username, tenant_id=ta.tenant_id)
                r_denied = client.post(
                    "/api/v1/tenant/assessments/results/exports",
                    headers=_auth(tok_readonly),
                    json={"scope": "all_filtered", "query": {"page": 1, "page_size": 20}},
                )
                assert r_denied.status_code == 403, r_denied.text
                assert r_denied.json()["code"] == ErrorCode.PERMISSION_DENIED

                # 读权限与导出权限处于不相交部门域 -> 403 PERMISSION_DENIED
                _create_role_and_assign(
                    client,
                    admin_headers=admin_a_headers,
                    code="res_export_disjoint",
                    name="跨部门仅导出权",
                    permission_codes=[ASSESSMENT_RESULT_EXPORT],
                    scope_type=TenantDataScopeType.DEPARTMENT,
                    scope_department_ids=[],
                    field_policies=[],
                    employee_id=zm_emp_id,
                    assign_department_id=finance_dept,
                )
                r_disjoint = client.post(
                    "/api/v1/tenant/assessments/results/exports",
                    headers=_auth(tok_readonly),
                    json={"scope": "all_filtered", "query": {"page": 1, "page_size": 20}},
                )
                assert r_disjoint.status_code == 403, r_disjoint.text
                assert r_disjoint.json()["code"] == ErrorCode.PERMISSION_DENIED

                # ------------------------------------------------------------------
                # 2. 逐域字段策略（sales_1 明文 + sales_2 脱敏）+ 范围外(finance)剔除 + 水印 + 授权快照
                # ------------------------------------------------------------------
                # 新建干净的业务经理账号（无黄金样表既有角色干扰），分配 sales_1(明文) + sales_2(脱敏)
                r_mgr = client.post(
                    "/api/v1/tenant/users/employees",
                    headers=admin_a_headers,
                    json={
                        "account": {
                            "mode": "new",
                            "username": "assess_export_mgr",
                            "email": "assess_export_mgr@alpha.example.com",
                            "display_name": "考核导出经理",
                        },
                        "employee_no": "MGR_EXP_01",
                        "display_name": "考核导出经理",
                        "primary_department_id": str(sales_1_dept),
                        "part_time_department_ids": [],
                        "position": "考核经理",
                    },
                )
                assert r_mgr.status_code == 201, r_mgr.text
                mgr_data = r_mgr.json()
                zhang_emp_id = UUID(mgr_data["employee_id"])
                mgr_username = str(mgr_data["username"])
                mgr_init_pwd = str(mgr_data["initial_password"])

                # 完成首次强制改密后进入租户 A
                client.cookies.clear()
                r_m_login = client.post(
                    "/api/v1/session/login",
                    json={"login": mgr_username, "password": mgr_init_pwd},
                )
                assert r_m_login.status_code == 200, r_m_login.text
                r_m_pwd = client.post(
                    "/api/v1/session/password",
                    headers=_auth(r_m_login.json()["access_token"]),
                    json={
                        "current_password": mgr_init_pwd,
                        "new_password": GOLDEN_ACCOUNT_PASSWORD,
                        "new_password_confirm": GOLDEN_ACCOUNT_PASSWORD,
                    },
                )
                assert r_m_pwd.status_code == 200, r_m_pwd.text
                client.cookies.clear()

                role_s1_id, assign_s1_id = _create_role_and_assign(
                    client,
                    admin_headers=admin_a_headers,
                    code="res_exp_s1_plain",
                    name="一部结果导出明文",
                    permission_codes=[ASSESSMENT_RESULT_READ, ASSESSMENT_RESULT_EXPORT],
                    scope_type=TenantDataScopeType.DEPARTMENT,
                    scope_department_ids=[],
                    field_policies=[{"field_key": FIELD_EMPLOYEE_PHONE, "level": FieldPolicyLevel.PLAIN.value}],
                    employee_id=zhang_emp_id,
                    assign_department_id=sales_1_dept,
                )
                role_s2_id, assign_s2_id = _create_role_and_assign(
                    client,
                    admin_headers=admin_a_headers,
                    code="res_exp_s2_mask",
                    name="二部结果导出脱敏",
                    permission_codes=[ASSESSMENT_RESULT_READ, ASSESSMENT_RESULT_EXPORT],
                    scope_type=TenantDataScopeType.DEPARTMENT,
                    scope_department_ids=[],
                    field_policies=[{"field_key": FIELD_EMPLOYEE_PHONE, "level": FieldPolicyLevel.MASK.value}],
                    employee_id=zhang_emp_id,
                    assign_department_id=sales_2_dept,
                )
                tok_zhang = _login_tenant(client, username=mgr_username, tenant_id=ta.tenant_id)

                r_sync = client.post(
                    "/api/v1/tenant/assessments/results/exports",
                    headers=_auth(tok_zhang),
                    json={
                        "scope": "all_filtered",
                        "query": {
                            "scheme_id": str(seeded["scheme_id"]),
                            "assessment_month": "2026-10",
                            "sort_by": "rank",
                            "sort_order": "asc",
                            "page": 1,
                            "page_size": 20,
                        },
                    },
                )
                assert r_sync.status_code == 201, r_sync.text
                sync_job = r_sync.json()
                assert sync_job["status"] == "ready"
                assert sync_job["row_count"] == 2
                assert sync_job["file_name"].startswith("考核结果_")
                sync_export_id = sync_job["export_id"]

                # 查询状态接口正常返回
                r_get = client.get(
                    f"/api/v1/tenant/assessments/results/exports/{sync_export_id}",
                    headers=_auth(tok_zhang),
                )
                assert r_get.status_code == 200, r_get.text
                assert r_get.json()["status"] == "ready"

                # 下载并解析 .xlsx（验证水印、列、逐域字段策略、范围外 R3 已被剔除）
                r_dl = client.get(
                    f"/api/v1/tenant/assessments/results/exports/{sync_export_id}/file",
                    headers=_auth(tok_zhang),
                )
                assert r_dl.status_code == 200, r_dl.text
                assert "filename*=UTF-8''" in r_dl.headers["content-disposition"]
                header_wm, footer_wm, row1_wm, headers, rows = _parse_xlsx(r_dl.content)
                for wm in (header_wm, footer_wm, row1_wm):
                    assert f"导出人：考核导出经理（{mgr_username}）" in wm
                    assert f"租户：{ta.name}" in wm
                    assert "导出时间：" in wm

                emp_no_idx = headers.index("工号")
                phone_idx = headers.index("手机号")
                dept_idx = headers.index("固化部门")
                score_idx = headers.index("综合总分")
                assert [row[emp_no_idx] for row in rows] == ["R1", "R2"]
                assert rows[0][phone_idx] == r1_plain_phone
                assert rows[0][dept_idx] == "销售一部"
                assert rows[0][score_idx] == "93.00"
                assert rows[1][phone_idx] == r2_masked_phone
                assert rows[1][dept_idx] == "销售二部"
                assert rows[1][score_idx] == "86.50"

                # 核对数据库 ExportSnapshotRow 持久化了主键、固化部门域与手机号字段策略
                async def _assert_snapshot_rows() -> None:
                    p_eng = create_platform_engine(p_url)
                    p_fac = create_platform_session_factory(p_eng)
                    pool = TenantEnginePool()
                    try:
                        async with (
                            p_fac() as p_s,
                            open_tenant_session(ta.tenant_id, platform_session=p_s, engine_pool=pool) as t_s,
                        ):
                            snaps = list(
                                (
                                    await t_s.execute(
                                        select(ExportSnapshotRow)
                                        .where(ExportSnapshotRow.export_job_id == UUID(sync_export_id))
                                        .order_by(ExportSnapshotRow.row_index.asc())
                                    )
                                )
                                .scalars()
                                .all()
                            )
                            assert len(snaps) == 2
                            assert snaps[0].object_id == seeded["res_r1_id"]
                            assert snaps[0].domain_id == sales_1_dept
                            assert snaps[0].field_levels == {FIELD_EMPLOYEE_PHONE: "plain"}
                            assert snaps[1].object_id == seeded["res_r2_id"]
                            assert snaps[1].domain_id == sales_2_dept
                            assert snaps[1].field_levels == {FIELD_EMPLOYEE_PHONE: "mask"}
                    finally:
                        await pool.dispose_all()
                        await p_eng.dispose()

                asyncio.run(_assert_snapshot_rows())

                # ------------------------------------------------------------------
                # 3. current_page 范围导出（page=1, page_size=1 仅导第 1 条 R1）+ 0 行 empty
                # ------------------------------------------------------------------
                r_page1 = client.post(
                    "/api/v1/tenant/assessments/results/exports",
                    headers=_auth(tok_zhang),
                    json={
                        "scope": "current_page",
                        "query": {
                            "scheme_id": str(seeded["scheme_id"]),
                            "assessment_month": "2026-10",
                            "sort_by": "total_score",
                            "sort_order": "desc",
                            "page": 1,
                            "page_size": 1,
                        },
                    },
                )
                assert r_page1.status_code == 201, r_page1.text
                assert r_page1.json()["row_count"] == 1
                dl_p1 = client.get(
                    f"/api/v1/tenant/assessments/results/exports/{r_page1.json()['export_id']}/file",
                    headers=_auth(tok_zhang),
                )
                assert dl_p1.status_code == 200
                _, _, _, p1_headers, p1_rows = _parse_xlsx(dl_p1.content)
                assert [row[p1_headers.index("工号")] for row in p1_rows] == ["R1"]

                # 筛选 0 行 -> 201 empty（非 403）
                r_empty = client.post(
                    "/api/v1/tenant/assessments/results/exports",
                    headers=_auth(tok_zhang),
                    json={
                        "scope": "all_filtered",
                        "query": {"keyword": "NO_MATCH_9999", "page": 1, "page_size": 20},
                    },
                )
                assert r_empty.status_code == 201, r_empty.text
                assert r_empty.json()["status"] == "empty"
                assert r_empty.json()["row_count"] == 0

                # ------------------------------------------------------------------
                # 4. 调岗部门固化隔离 + hide 策略空单元格
                # ------------------------------------------------------------------
                # 将 R1 从 sales_1 调岗至 sales_2 并改名：历史结果固化在 sales_1，不随调岗泄露给 sales_2 经理
                async def _transfer_r1_to_sales2() -> None:
                    p_eng = create_platform_engine(p_url)
                    p_fac = create_platform_session_factory(p_eng)
                    pool = TenantEnginePool()
                    try:
                        async with (
                            p_fac() as p_s,
                            open_tenant_session(ta.tenant_id, platform_session=p_s, engine_pool=pool) as t_s,
                            t_s.begin(),
                        ):
                            await t_s.execute(
                                update(Employee)
                                .where(Employee.id == r1_emp_id)
                                .values(primary_department_id=sales_2_dept, display_name="员工甲一已调岗")
                            )
                    finally:
                        await pool.dispose_all()
                        await p_eng.dispose()

                asyncio.run(_transfer_r1_to_sales2())

                # 给陈静分配仅 sales_2 读+导出且无手机号策略（陈静在 sales_2 无任何既有角色 -> hide）
                lina_acc = sample.accounts["陈静"]
                lina_emp_id = lina_acc.employee_ids_by_tenant["A"]
                _create_role_and_assign(
                    client,
                    admin_headers=admin_a_headers,
                    code="res_exp_s2_hide",
                    name="二部结果导出隐藏手机",
                    permission_codes=[ASSESSMENT_RESULT_READ, ASSESSMENT_RESULT_EXPORT],
                    scope_type=TenantDataScopeType.DEPARTMENT,
                    scope_department_ids=[],
                    field_policies=[],
                    employee_id=lina_emp_id,
                    assign_department_id=sales_2_dept,
                )
                tok_lina = _login_tenant(client, username=lina_acc.username, tenant_id=ta.tenant_id)
                r_lina = client.post(
                    "/api/v1/tenant/assessments/results/exports",
                    headers=_auth(tok_lina),
                    json={"scope": "all_filtered", "query": {"page": 1, "page_size": 20}},
                )
                assert r_lina.status_code == 201, r_lina.text
                dl_lina = client.get(
                    f"/api/v1/tenant/assessments/results/exports/{r_lina.json()['export_id']}/file",
                    headers=_auth(tok_lina),
                )
                assert dl_lina.status_code == 200
                _, _, _, lina_headers, lina_rows = _parse_xlsx(dl_lina.content)
                # R1 虽已调入 sales_2，但其 2026-10 结果固化在 sales_1，李娜只应导出 R2 且手机号为 ""（hide）
                assert [row[lina_headers.index("工号")] for row in lina_rows] == ["R2"]
                assert lina_rows[0][lina_headers.index("手机号")] == ""

                # ------------------------------------------------------------------
                # 5. 超同步上限转异步（202 queued -> outbox -> worker -> 任务中心 -> 下载 & 失败重试）
                # ------------------------------------------------------------------
                monkeypatch.setattr(exports_service, "get_export_sync_max_rows", lambda _tid=None: 1)
                r_async = client.post(
                    "/api/v1/tenant/assessments/results/exports",
                    headers=_auth(tok_zhang),
                    json={
                        "scope": "all_filtered",
                        "query": {
                            "scheme_id": str(seeded["scheme_id"]),
                            "assessment_month": "2026-10",
                            "page": 1,
                            "page_size": 20,
                        },
                    },
                )
                assert r_async.status_code == 202, r_async.text
                async_export_id = r_async.json()["export_id"]
                assert r_async.json()["status"] == "queued"

                # 先模拟技术性渲染失败 -> failed 且任务中心标记可重试 -> 手动 retry 后成功
                original_render = exports_service.render_xlsx_bytes

                def _boom_render(**_kwargs: object) -> bytes:
                    raise RuntimeError("disk full simulated")

                monkeypatch.setattr(exports_service, "render_xlsx_bytes", _boom_render)
                asyncio.run(
                    _relay_and_drain(
                        p_url,
                        tenant_id=ta.tenant_id,
                        storage_root=storage_root,
                        enc_key=enc_key,
                    )
                )
                monkeypatch.setattr(exports_service, "render_xlsx_bytes", original_render)

                r_failed_status = client.get(
                    f"/api/v1/tenant/assessments/results/exports/{async_export_id}",
                    headers=_auth(tok_zhang),
                )
                assert r_failed_status.status_code == 200
                assert r_failed_status.json()["status"] == "failed"

                # 任务中心可见异步导出任务（kind=assessments.export_results，支持重试）
                r_tasks = client.get(
                    "/api/v1/me/tasks",
                    headers=_auth(tok_zhang),
                    params={"kind": "assessments.export_results"},
                )
                assert r_tasks.status_code == 200, r_tasks.text
                task_items = r_tasks.json()["items"]
                assert len(task_items) == 1
                assert task_items[0]["kind"] == "assessments.export_results"
                assert task_items[0]["status"] == "failed"
                assert task_items[0]["retryable"] is True
                assert task_items[0]["retry_operation"] == "retryAssessmentResultExport"

                # 发起手动重试 -> 202 queued -> relay & drain -> ready & 可下载
                r_retry = client.post(
                    f"/api/v1/tenant/assessments/results/exports/{async_export_id}/retry",
                    headers=_auth(tok_zhang),
                )
                assert r_retry.status_code == 202, r_retry.text
                assert r_retry.json()["status"] == "queued"

                asyncio.run(
                    _relay_and_drain(
                        p_url,
                        tenant_id=ta.tenant_id,
                        storage_root=storage_root,
                        enc_key=enc_key,
                    )
                )

                r_done_tasks = client.get(
                    "/api/v1/me/tasks",
                    headers=_auth(tok_zhang),
                    params={"kind": "assessments.export_results"},
                )
                assert r_done_tasks.status_code == 200
                done_task = r_done_tasks.json()["items"][0]
                assert done_task["status"] == "succeeded"
                assert done_task["run_no"] == 2
                assert done_task["result_action"] == {
                    "type": "download_export",
                    "subject_id": async_export_id,
                }

                r_async_dl = client.get(
                    f"/api/v1/tenant/assessments/results/exports/{async_export_id}/file",
                    headers=_auth(tok_zhang),
                )
                assert r_async_dl.status_code == 200, r_async_dl.text
                _, _, _, async_headers, async_rows = _parse_xlsx(r_async_dl.content)
                assert [row[async_headers.index("工号")] for row in async_rows] == ["R1", "R2"]

                # ------------------------------------------------------------------
                # 6. 跨租户隔离：租户 B 管理员凭租户 A export_id 查询/下载/重试 -> 404 NOT_FOUND
                # ------------------------------------------------------------------
                tok_admin_b = _login_tenant(
                    client,
                    username=tb.initial_admin_username,
                    tenant_id=tb.tenant_id,
                )
                for method, path in (
                    ("GET", f"/api/v1/tenant/assessments/results/exports/{sync_export_id}"),
                    ("GET", f"/api/v1/tenant/assessments/results/exports/{sync_export_id}/file"),
                    ("POST", f"/api/v1/tenant/assessments/results/exports/{sync_export_id}/retry"),
                ):
                    resp_cross = client.request(method, path, headers=_auth(tok_admin_b))
                    assert resp_cross.status_code == 404, (
                        f"跨租户访问 {method} {path} 必须返回 404，实际 {resp_cross.status_code}: {resp_cross.text}"
                    )
                    assert resp_cross.json()["code"] == ErrorCode.NOT_FOUND

                # ------------------------------------------------------------------
                # 7. 下载逐行对称复核（ADR 0004）：字段策略/导出权/读权/范围收窄 -> 409 EXPORT_STALE
                # ------------------------------------------------------------------
                # 7a) 收窄 sales_1 角色手机号策略：plain -> mask -> 旧文件(记录了 plain) 被拒 409 EXPORT_STALE
                r_get_s1 = client.get(f"/api/v1/tenant/roles/{role_s1_id}", headers=admin_a_headers)
                assert r_get_s1.status_code == 200
                s1_ver = int(r_get_s1.json()["version"])
                r_narrow_field = client.put(
                    f"/api/v1/tenant/roles/{role_s1_id}",
                    headers=admin_a_headers,
                    json={
                        "name": "一部结果导出脱敏",
                        "permission_codes": [ASSESSMENT_RESULT_READ, ASSESSMENT_RESULT_EXPORT],
                        "data_scope": {
                            "type": TenantDataScopeType.DEPARTMENT.value,
                            "department_ids": [],
                        },
                        "field_policies": [{"field_key": FIELD_EMPLOYEE_PHONE, "level": FieldPolicyLevel.MASK.value}],
                        "version": s1_ver,
                    },
                )
                assert r_narrow_field.status_code == 200, r_narrow_field.text

                r_stale_field = client.get(
                    f"/api/v1/tenant/assessments/results/exports/{sync_export_id}/file",
                    headers=_auth(tok_zhang),
                )
                assert r_stale_field.status_code == 409, r_stale_field.text
                assert r_stale_field.json()["code"] == ErrorCode.EXPORT_STALE
                assert r_stale_field.json()["detail"]["reason"] == "authorization_changed"

                # 恢复 plain 策略，验证立即恢复可下载（确认不是假阳性）
                r_restore_field = client.put(
                    f"/api/v1/tenant/roles/{role_s1_id}",
                    headers=admin_a_headers,
                    json={
                        "name": "一部结果导出明文",
                        "permission_codes": [ASSESSMENT_RESULT_READ, ASSESSMENT_RESULT_EXPORT],
                        "data_scope": {
                            "type": TenantDataScopeType.DEPARTMENT.value,
                            "department_ids": [],
                        },
                        "field_policies": [{"field_key": FIELD_EMPLOYEE_PHONE, "level": FieldPolicyLevel.PLAIN.value}],
                        "version": int(r_narrow_field.json()["version"]),
                    },
                )
                assert r_restore_field.status_code == 200
                r_ok_again = client.get(
                    f"/api/v1/tenant/assessments/results/exports/{sync_export_id}/file",
                    headers=_auth(tok_zhang),
                )
                assert r_ok_again.status_code == 200

                # 7b) 撤销 sales_2 的 assessment:result:export 权限（保留 read）-> 409 EXPORT_STALE
                r_get_s2 = client.get(f"/api/v1/tenant/roles/{role_s2_id}", headers=admin_a_headers)
                assert r_get_s2.status_code == 200
                r_drop_export = client.put(
                    f"/api/v1/tenant/roles/{role_s2_id}",
                    headers=admin_a_headers,
                    json={
                        "name": "二部仅读无导出",
                        "permission_codes": [ASSESSMENT_RESULT_READ],
                        "data_scope": {
                            "type": TenantDataScopeType.DEPARTMENT.value,
                            "department_ids": [],
                        },
                        "field_policies": [{"field_key": FIELD_EMPLOYEE_PHONE, "level": FieldPolicyLevel.MASK.value}],
                        "version": int(r_get_s2.json()["version"]),
                    },
                )
                assert r_drop_export.status_code == 200
                r_stale_export = client.get(
                    f"/api/v1/tenant/assessments/results/exports/{sync_export_id}/file",
                    headers=_auth(tok_zhang),
                )
                assert r_stale_export.status_code == 409, r_stale_export.text
                assert r_stale_export.json()["code"] == ErrorCode.EXPORT_STALE
                assert r_stale_export.json()["detail"]["reason"] == "authorization_changed"

                # 7c) 恢复 export 但撤销 sales_2 的 assessment:result:read -> 409 EXPORT_STALE
                r_drop_read = client.put(
                    f"/api/v1/tenant/roles/{role_s2_id}",
                    headers=admin_a_headers,
                    json={
                        "name": "二部仅导出无读权",
                        "permission_codes": [ASSESSMENT_RESULT_EXPORT],
                        "data_scope": {
                            "type": TenantDataScopeType.DEPARTMENT.value,
                            "department_ids": [],
                        },
                        "field_policies": [{"field_key": FIELD_EMPLOYEE_PHONE, "level": FieldPolicyLevel.MASK.value}],
                        "version": int(r_drop_export.json()["version"]),
                    },
                )
                assert r_drop_read.status_code == 200
                r_stale_read = client.get(
                    f"/api/v1/tenant/assessments/results/exports/{sync_export_id}/file",
                    headers=_auth(tok_zhang),
                )
                assert r_stale_read.status_code == 409, r_stale_read.text
                assert r_stale_read.json()["code"] == ErrorCode.EXPORT_STALE
                assert r_stale_read.json()["detail"]["reason"] == "authorization_changed"

                # 7d) 恢复角色后，通过移除 sales_2 角色分配收窄部门范围 -> 409 EXPORT_STALE
                r_restore_s2 = client.put(
                    f"/api/v1/tenant/roles/{role_s2_id}",
                    headers=admin_a_headers,
                    json={
                        "name": "二部结果导出脱敏",
                        "permission_codes": [ASSESSMENT_RESULT_READ, ASSESSMENT_RESULT_EXPORT],
                        "data_scope": {
                            "type": TenantDataScopeType.DEPARTMENT.value,
                            "department_ids": [],
                        },
                        "field_policies": [{"field_key": FIELD_EMPLOYEE_PHONE, "level": FieldPolicyLevel.MASK.value}],
                        "version": int(r_drop_read.json()["version"]),
                    },
                )
                assert r_restore_s2.status_code == 200
                r_revoke_assign = client.delete(
                    f"/api/v1/tenant/roles/assignments/{assign_s2_id}",
                    headers=admin_a_headers,
                )
                assert r_revoke_assign.status_code == 204, r_revoke_assign.text
                r_stale_scope = client.get(
                    f"/api/v1/tenant/assessments/results/exports/{sync_export_id}/file",
                    headers=_auth(tok_zhang),
                )
                assert r_stale_scope.status_code == 409, r_stale_scope.text
                assert r_stale_scope.json()["code"] == ErrorCode.EXPORT_STALE
                assert r_stale_scope.json()["detail"]["reason"] == "authorization_changed"

                # 7e) 验证同域拒绝规则同样触发 EXPORT_STALE（针对仅含 R1 的 page1 导出）
                async def _insert_deny_export_s1() -> None:
                    p_eng = create_platform_engine(p_url)
                    p_fac = create_platform_session_factory(p_eng)
                    pool = TenantEnginePool()
                    try:
                        async with (
                            p_fac() as p_s,
                            open_tenant_session(ta.tenant_id, platform_session=p_s, engine_pool=pool) as t_s,
                            t_s.begin(),
                        ):
                            t_s.add(
                                EmployeeDenyRule(
                                    id=uuid4(),
                                    employee_id=zhang_emp_id,
                                    department_id=sales_1_dept,
                                    rule_type=TenantDenyRuleType.PERMISSION.value,
                                    permission_code=ASSESSMENT_RESULT_EXPORT,
                                    created_by_employee_id=admin_emp_id,
                                    created_at=now,
                                )
                            )
                            pv = (
                                await t_s.execute(select(PolicyVersion).where(PolicyVersion.id == 1).with_for_update())
                            ).scalar_one()
                            pv.version += 1
                    finally:
                        await pool.dispose_all()
                        await p_eng.dispose()

                asyncio.run(_insert_deny_export_s1())
                r_stale_deny = client.get(
                    f"/api/v1/tenant/assessments/results/exports/{r_page1.json()['export_id']}/file",
                    headers=_auth(tok_zhang),
                )
                assert r_stale_deny.status_code == 409, r_stale_deny.text
                assert r_stale_deny.json()["code"] == ErrorCode.EXPORT_STALE
                assert r_stale_deny.json()["detail"]["reason"] == "authorization_changed"
                assert assign_s1_id
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))
