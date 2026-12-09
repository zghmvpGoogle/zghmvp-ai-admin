"""考核域 AI 页面能力与只读助手工具全链路集成测试（真实 PG 18 + TestModel / FunctionModel，#218）。

覆盖：
1. @ai_list_filter("assessments.results")：
   - 自然语言（如「销售一部 80 分以下的人」）解析为结构化筛选条件；
   - 外发给模型的上下文仅含调用人可见固化部门与方案，绝不泄露范围外部门或任何员工工号/姓名/手机号；
   - 模型越权输出范围外部门时由服务端再校验器剔除并记入 unresolved；
   - 缺少 assessment:result:read 权限返回 403 且零模型调用。
2. @ai_record_summary("assessments.result")：
   - 范围内单条结果返回中文摘要（record_count=1），发往模型的外发载荷以「员工 #1」代替身份，零工号/姓名/手机号；
   - 范围外、员工调岗后历史固化部门隔离与跨租户访问均返回 404 NOT_FOUND 且零模型调用；
   - 缺少 assessment:result:read 返回 403。
3. 只读助手工具 assessment_results_summary：
   - 工具清单按权限动态装配（无 assessment:result:read 不出现在 function_tools，含 TestModel 验证）；
   - 部门 A 经理与部门 B 经理分别仅汇总各自数据范围内结果，跨部门查询返回「无权限或不存在」；
   - 发往模型的工具返回与上下文仅含匿名序号（员工 #1…），零工号/姓名/手机号。
4. 只读助手工具 assessment_indicator_explain：
   - 准确解释可见已发布公式中指标的权重、输入列、原文出处与中文算子步骤，零员工 PII；
   - 范围外方案与跨租户方案返回「无权限或不存在」；无权限用户工具清单不包含该工具。
"""

from __future__ import annotations

import asyncio
import inspect
import json
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable, Generator
from contextlib import contextmanager
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from pydantic import SecretStr
from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, DeltaToolCalls, FunctionModel
from pydantic_ai.models.test import TestModel
from sqlalchemy import create_engine, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from app.ai.providers import build_provider_key_aad
from app.auth.field_policy import FIELD_EMPLOYEE_PHONE, FieldPolicyLevel
from app.auth.guard import get_clock
from app.auth.permissions import AI_ASSISTANT_USE, ASSESSMENT_RESULT_READ, USER_EMPLOYEE_READ
from app.core.errors import ErrorCode
from app.core.secret_box import SecretBox, generate_encryption_key
from app.core.security import hash_password
from app.core.settings import AppEnv, FileDeliveryMode, Settings
from app.db.ai_enums import AiProviderCode, AiScene
from app.db.platform.accounts import PlatformAccount, PlatformAdmin, PlatformAdminStatus
from app.db.platform.ai import AiModel, AiPlatformSceneRoute, AiProvider
from app.db.platform.plans import Plan
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.platform.tenants import TenantMembership, TenantMembershipStatus
from app.db.tenant.assessments import AssessmentFormulaVersion, AssessmentFormulaVersionStatus
from app.db.tenant.employees import Employee, EmployeeType
from app.db.tenant.rbac import PolicyVersion, TenantDataScopeType
from app.engine.formulas import FormulaDefinition
from app.main import create_app
from app.modules.assessments.diff import compute_definition_hash
from app.tasks.app import import_task_modules
from app.tasks.outbox_relay import relay_tenant_outbox
from app.tasks.worker import drain_queued_tasks_once
from app.tenancy import TenantEnginePool, open_tenant_session
from tests.conftest import require_test_pg_admin_url, temporary_platform_database
from tests.fixtures.permission_matrix_sample import (
    GOLDEN_ACCOUNT_PASSWORD,
    build_golden_sample,
    cleanup_golden_sample,
)

GOLDEN_NOV_DIR = Path(__file__).resolve().parents[1] / "golden" / "2026_11"


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "X-Requested-With": "XMLHttpRequest"}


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


def _ui_user_msg(text_val: str) -> dict[str, Any]:
    return {
        "id": f"msg_{uuid4().hex[:8]}",
        "role": "user",
        "parts": [{"type": "text", "text": text_val}],
    }


def _parse_sse_events(raw_text: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for line in raw_text.splitlines():
        if not line.startswith("data: "):
            continue
        payload = line[6:].strip()
        if not payload or payload == "[DONE]":
            continue
        parsed = json.loads(payload)
        if isinstance(parsed, dict):
            events.append(parsed)
    return events


def _dump_messages_text(messages: list[ModelMessage]) -> str:
    chunks: list[str] = []
    for msg in messages:
        for part in msg.parts:
            content = getattr(part, "content", None)
            if isinstance(content, str):
                chunks.append(content)
            elif content is not None:
                chunks.append(json.dumps(content, ensure_ascii=False, default=str))
    return "\n".join(chunks)


def _make_streaming_model(
    fn: Callable[[list[ModelMessage], AgentInfo], ModelResponse | Awaitable[ModelResponse]],
) -> FunctionModel:
    async def _stream(messages: list[ModelMessage], info: AgentInfo) -> AsyncIterator[str | DeltaToolCalls]:
        resp = fn(messages, info)
        if inspect.isawaitable(resp):
            resp = await resp
        assert isinstance(resp, ModelResponse)
        tool_idx = 0
        for part in resp.parts:
            if isinstance(part, TextPart):
                yield part.content
            elif isinstance(part, ToolCallPart):
                args_str = part.args if isinstance(part.args, str) else json.dumps(part.args or {}, ensure_ascii=False)
                yield {
                    tool_idx: DeltaToolCall(
                        name=part.tool_name,
                        json_args=args_str,
                        tool_call_id=part.tool_call_id,
                    )
                }
                tool_idx += 1

    return FunctionModel(function=fn, stream_function=_stream)


@contextmanager
def _temporary_biz_pg(admin_url_raw: str, *, db_name: str) -> Generator[tuple[str, int, str, str, str]]:
    admin_url = make_url(admin_url_raw)
    host = admin_url.host or "127.0.0.1"
    port = int(admin_url.port or 5432)
    ro_user = f"ai_ro_{uuid4().hex[:10]}"
    ro_password = f"AiRoPass#{uuid4().hex[:12]}"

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


async def _seed_all_ai_routes(db_url: str, *, enc_key: str) -> None:
    box = SecretBox(enc_key)
    engine = create_platform_engine(db_url)
    factory = create_platform_session_factory(engine)
    try:
        async with factory() as s, s.begin():
            adm = PlatformAccount(
                id=uuid4(),
                username=f"ai_adm_{uuid4().hex[:6]}",
                display_name="平台管理员",
                email=f"ai_{uuid4().hex[:6]}@example.com",
                password_hash=hash_password(GOLDEN_ACCOUNT_PASSWORD),
                password_change_required=False,
            )
            s.add(adm)
            await s.flush()
            s.add(PlatformAdmin(account_id=adm.id, status=PlatformAdminStatus.ENABLED))
            s.add(
                AiProvider(
                    provider_code=AiProviderCode.DEEPSEEK,
                    enabled=True,
                    api_key_ciphertext=box.encrypt(
                        "sk-test-platform-key-9999",
                        aad=build_provider_key_aad(AiProviderCode.DEEPSEEK, tenant_id=None),
                    ),
                    key_last4="9999",
                    version=1,
                    updated_by_account_id=adm.id,
                )
            )
            model = AiModel(
                provider_code=AiProviderCode.DEEPSEEK,
                model_name="deepseek-chat",
                display_name="DeepSeek Chat",
                input_price_per_million=Decimal("2.0"),
                output_price_per_million=Decimal("8.0"),
                enabled=True,
                version=1,
                updated_by_account_id=adm.id,
            )
            s.add(model)
            await s.flush()
            for scene in AiScene:
                s.add(
                    AiPlatformSceneRoute(
                        scene=scene,
                        primary_model_id=model.id,
                        backup_model_id=None,
                        prompt_version="v1",
                        version=1,
                        updated_by_account_id=adm.id,
                    )
                )
            await s.execute(update(Plan).values(ai_requests_per_user_per_minute=200))
    finally:
        await engine.dispose()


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


def test_assessment_ai_page_specs_and_readonly_tools_full_boundary(tmp_path: Path) -> None:
    """全链路验证考核 AI 筛选、单条匿名摘要与两项只读助手工具的权限、数据范围、调岗/跨租户隔离与零 PII 外发。"""
    admin_url = require_test_pg_admin_url()
    storage_root = (tmp_path / "storage_ai_218").resolve()
    storage_root.mkdir(parents=True, exist_ok=True)
    enc_key = generate_encryption_key()
    now = datetime(2026, 12, 9, 9, 0, 0, tzinfo=UTC)
    biz_db_name = f"biz_ai218_{uuid4().hex[:8]}"
    formula = FormulaDefinition.model_validate_json((GOLDEN_NOV_DIR / "formula.json").read_text(encoding="utf-8"))

    with (
        temporary_platform_database(admin_url) as (_db_name, p_url),
        _temporary_biz_pg(admin_url, db_name=biz_db_name) as (pg_host, pg_port, pg_db, pg_user, pg_pass),
    ):
        sample = asyncio.run(build_golden_sample(p_url))
        try:
            asyncio.run(_seed_all_ai_routes(p_url, enc_key=enc_key))
            ta = sample.tenants["A"]
            tb = sample.tenants["B"]
            root_dept = ta.departments["root"]
            sales1_dept = ta.departments["sales_1"]
            finance_dept = ta.departments["finance"]

            # 1) 在租户 A 构造 3 名带明显工号/姓名/手机号的员工（销售一部 2 人 + 财务部 1 人），以及 3 名管理者/无权人
            async def _seed_employees() -> dict[str, tuple[UUID, UUID, str]]:
                p_eng = create_platform_engine(p_url)
                p_fac = create_platform_session_factory(p_eng)
                pool = TenantEnginePool()
                created: dict[str, tuple[UUID, UUID, str]] = {}
                specs = [
                    ("s1_high", "EMP-S1-101", "陈高分销售", sales1_dept, "13800138101"),
                    ("s1_low", "EMP-S1-102", "周待提升销售", sales1_dept, "13800138102"),
                    ("fin_emp", "EMP-FIN-201", "吴机密财务", finance_dept, "13800138201"),
                    ("mgr_s1", "MGR-S1-001", "销售一部经理", sales1_dept, "13900139101"),
                    ("mgr_fin", "MGR-FIN-001", "财务部经理", finance_dept, "13900139201"),
                    ("no_perm", "USR-NO-001", "无考核权限员工", sales1_dept, "13900139301"),
                ]
                try:
                    acc_map: dict[str, tuple[UUID, str]] = {}
                    async with p_fac() as p_s:
                        for key, _emp_no, name, _dept_id, _phone in specs:
                            acc_id = uuid4()
                            uname = f"ai218_{key}_{uuid4().hex[:5]}"
                            p_s.add(
                                PlatformAccount(
                                    id=acc_id,
                                    username=uname,
                                    display_name=name,
                                    email=f"{uname}@alpha.example.com",
                                    password_hash=hash_password(GOLDEN_ACCOUNT_PASSWORD),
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

            # 写入业务库 2026-11 数据：EMP-S1-101 高分，EMP-S1-102 低分(<80)，EMP-FIN-201 财务部
            _exec_biz_sql(
                admin_url,
                db_name=biz_db_name,
                statements=[
                    """
                    INSERT INTO monthly_sales_nov VALUES
                    ('2026-11', 'EMP-S1-101', 'S1', 124000, 100000, 10.0, 96000, 100000, 0.0, 5.0),
                    ('2026-11', 'EMP-S1-102', 'S1', 70000,  100000, 0.0,  75000, 100000, 5.0, 5.0),
                    ('2026-11', 'EMP-FIN-201', 'FIN', 95000, 100000, 5.0, 90000, 100000, 2.0, 5.0)
                    """
                ],
            )

            # 控制模拟模型行为与捕获全部发往模型的载荷
            model_calls: list[dict[str, Any]] = []
            mode_state: dict[str, Any] = {
                "mode": "page",
                "structured_args": {},
                "chat_tool_calls": [],
                "use_test_model": False,
                "observed_tool_names": [],
            }

            def _mock_model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
                dumped = _dump_messages_text(messages)
                tool_names = [t.name for t in info.function_tools]
                model_calls.append({"messages": dumped, "tool_names": tool_names})
                mode_state["observed_tool_names"] = tool_names

                if mode_state["mode"] == "page":
                    out_tool_name = info.output_tools[0].name if info.output_tools else "final_result"
                    return ModelResponse(
                        parts=[
                            ToolCallPart(
                                tool_name=out_tool_name,
                                args=mode_state["structured_args"],
                                tool_call_id=f"out_{uuid4().hex[:6]}",
                            )
                        ]
                    )

                # Chat 模式：首轮发起指定只读工具调用，收到 tool-return 后汇总答复
                if messages and isinstance(messages[-1], ModelRequest):
                    has_tool_return = any(getattr(p, "part_kind", "") == "tool-return" for p in messages[-1].parts)
                    if has_tool_return:
                        return ModelResponse(parts=[TextPart(content="已根据当前数据范围内的考核信息为您整理完成。")])

                pending_calls: list[ToolCallPart] = list(mode_state["chat_tool_calls"])
                if pending_calls:
                    return ModelResponse(parts=pending_calls)
                return ModelResponse(parts=[TextPart(content="已完成查询。")])

            def _model_builder(_target: object, _timeout: float) -> tuple[Any, None]:
                if mode_state["use_test_model"]:
                    tm = TestModel(call_tools=[], custom_output_text="TestModel 仅检查工具装配。")
                    mode_state["last_test_model"] = tm
                    return (tm, None)
                return (_make_streaming_model(_mock_model_fn), None)

            settings = Settings(
                platform_database_url=SecretStr(p_url),
                token_signing_key=SecretStr(secrets.token_hex(32)),
                config_encryption_key=SecretStr(enc_key),
                app_env=AppEnv.TEST,
                file_storage_root=storage_root,
                file_delivery_mode=FileDeliveryMode.DIRECT,
            )
            app = create_app(settings=settings)
            app.dependency_overrides[get_clock] = lambda: lambda: now
            app.state.ai_inner_model_builder = _model_builder

            with TestClient(app) as client:
                admin_tok = _login_tenant(client, username=ta.initial_admin_username, tenant_id=ta.tenant_id)
                tb_admin_tok = _login_tenant(client, username=tb.initial_admin_username, tenant_id=tb.tenant_id)
                admin_headers = _auth(admin_tok)

                # 2) 配置业务数据源、方案 1（全公司结果含销售一部与财务部）、方案 2（财务部专属方案）
                r_ds = client.post(
                    "/api/v1/tenant/data-sources",
                    headers=admin_headers,
                    json={
                        "code": "ai218_dw",
                        "name": "AI测试业务库",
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
                        "code": "sales_monthly_ai",
                        "name": "销售月度绩效方案",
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

                # 财务部专属方案（用于验证 Dept A 经理无法解释 Dept B 专属方案的指标）
                r_fin_scheme = client.post(
                    "/api/v1/tenant/assessments/schemes",
                    headers=admin_headers,
                    json={
                        "code": "finance_only_ai",
                        "name": "财务专属考核方案",
                        "department_id": str(finance_dept),
                        "default_data_source_id": ds_id,
                    },
                )
                assert r_fin_scheme.status_code == 201, r_fin_scheme.text
                fin_scheme_id = r_fin_scheme.json()["id"]
                r_fin_ver = client.post(
                    f"/api/v1/tenant/assessments/schemes/{fin_scheme_id}/versions",
                    headers=admin_headers,
                    json={
                        "effective_month": "2026-11",
                        "formula_definition": formula.model_dump(mode="json"),
                    },
                )
                assert r_fin_ver.status_code == 201, r_fin_ver.text
                fin_ver_id = UUID(r_fin_ver.json()["id"])

                expected_formula_hash = compute_definition_hash(formula)

                async def _publish_formulas() -> None:
                    p_eng = create_platform_engine(p_url)
                    p_fac = create_platform_session_factory(p_eng)
                    pool = TenantEnginePool()
                    try:
                        async with (
                            p_fac() as p_s,
                            open_tenant_session(ta.tenant_id, platform_session=p_s, engine_pool=pool) as t_s,
                        ):
                            for target_vid in (ver_id, fin_ver_id):
                                stmt = select(AssessmentFormulaVersion).where(AssessmentFormulaVersion.id == target_vid)
                                ver = (await t_s.execute(stmt)).scalar_one()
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

                asyncio.run(_publish_formulas())

                # 发起 2026-11 月度正式计算并完成落库
                r_run = client.post(
                    "/api/v1/tenant/assessments/runs",
                    headers=admin_headers,
                    json={"scheme_id": scheme_id, "assessment_month": "2026-11"},
                )
                assert r_run.status_code == 202, r_run.text
                asyncio.run(_relay_and_drain(p_url, tenant_id=ta.tenant_id, storage_root=storage_root, enc_key=enc_key))

                # 查出 3 条结果 ID
                r_all = client.get(
                    "/api/v1/tenant/assessments/results",
                    headers=admin_headers,
                    params={"scheme_id": scheme_id, "assessment_month": "2026-11", "page_size": 20},
                )
                assert r_all.status_code == 200, r_all.text
                by_emp_no = {item["employee_no"]: item for item in r_all.json()["items"]}
                assert set(by_emp_no.keys()) == {"EMP-S1-101", "EMP-S1-102", "EMP-FIN-201"}
                s1_high_res_id = str(by_emp_no["EMP-S1-101"]["id"])
                fin_res_id = str(by_emp_no["EMP-FIN-201"]["id"])

                # 3) 创建角色并分配给销售一部经理、财务部经理与无考核权限员工
                _create_role_and_assign(
                    client,
                    admin_headers=admin_headers,
                    code="ai_s1_mgr",
                    name="销售一部考核经理",
                    permission_codes=[AI_ASSISTANT_USE, ASSESSMENT_RESULT_READ],
                    scope_type=TenantDataScopeType.DEPARTMENT,
                    scope_department_ids=[],
                    field_policies=[{"field_key": FIELD_EMPLOYEE_PHONE, "level": FieldPolicyLevel.PLAIN.value}],
                    employee_id=seeded["mgr_s1"][0],
                    assign_department_id=sales1_dept,
                )
                _create_role_and_assign(
                    client,
                    admin_headers=admin_headers,
                    code="ai_fin_mgr",
                    name="财务部考核经理",
                    permission_codes=[AI_ASSISTANT_USE, ASSESSMENT_RESULT_READ],
                    scope_type=TenantDataScopeType.DEPARTMENT,
                    scope_department_ids=[],
                    field_policies=[{"field_key": FIELD_EMPLOYEE_PHONE, "level": FieldPolicyLevel.MASK.value}],
                    employee_id=seeded["mgr_fin"][0],
                    assign_department_id=finance_dept,
                )
                _create_role_and_assign(
                    client,
                    admin_headers=admin_headers,
                    code="ai_no_assess",
                    name="无考核权限角色",
                    permission_codes=[AI_ASSISTANT_USE, USER_EMPLOYEE_READ],
                    scope_type=TenantDataScopeType.ALL,
                    scope_department_ids=[],
                    field_policies=[],
                    employee_id=seeded["no_perm"][0],
                    assign_department_id=sales1_dept,
                )

                mgr_s1_tok = _login_tenant(client, username=seeded["mgr_s1"][2], tenant_id=ta.tenant_id)
                mgr_fin_tok = _login_tenant(client, username=seeded["mgr_fin"][2], tenant_id=ta.tenant_id)
                no_perm_tok = _login_tenant(client, username=seeded["no_perm"][2], tenant_id=ta.tenant_id)

                all_pii_tokens = (
                    "EMP-S1-101",
                    "EMP-S1-102",
                    "EMP-FIN-201",
                    "陈高分销售",
                    "周待提升销售",
                    "吴机密财务",
                    "13800138101",
                    "13800138102",
                    "13800138201",
                    "138****8101",
                    "138****8102",
                    "138****8201",
                )

                # ===========================================================
                # 场景 A：@ai_list_filter("assessments.results")
                # ===========================================================
                model_calls.clear()
                mode_state["mode"] = "page"
                mode_state["structured_args"] = {
                    "scheme_name": "销售月度绩效方案",
                    "assessment_month": "2026-11",
                    "department_name": "销售一部",
                    "max_score": 80,
                    "sort_by": "total_score",
                    "sort_order": "asc",
                    "explanation": "筛选销售一部 2026-11 总分 80 分以下结果并按总分升序排列",
                    "unresolved": [],
                }
                r_filter = client.post(
                    "/api/v1/tenant/ai/list-filter",
                    headers=_auth(mgr_s1_tok),
                    json={
                        "page_key": "assessments.results",
                        "query": "销售一部 80 分以下的人",
                        "current_filter": {"keyword": "张三 E1001", "min_score": 50},
                    },
                )
                assert r_filter.status_code == 200, r_filter.text
                f_body = r_filter.json()
                assert f_body["filter"]["scheme_id"] == scheme_id
                assert f_body["filter"]["assessment_month"] == "2026-11"
                assert f_body["filter"]["department_id"] == str(sales1_dept)
                assert f_body["filter"]["max_score"] == 80.0
                assert f_body["filter"]["sort_by"] == "total_score"
                assert f_body["filter"]["sort_order"] == "asc"

                # 校验发往模型的上下文：仅含销售一部，不含财务部、任何员工 PII 以及历史 current_filter.keyword
                assert len(model_calls) == 1
                filter_prompt = model_calls[-1]["messages"]
                assert "销售一部" in filter_prompt
                assert "财务部" not in filter_prompt
                assert str(finance_dept) not in filter_prompt
                assert "张三" not in filter_prompt
                assert "E1001" not in filter_prompt
                for pii in all_pii_tokens:
                    assert pii not in filter_prompt

                # 模型返回无效 UUID 作为 scheme_id/department_id 时，应顺延回退匹配有效的 scheme_name/department_name
                mode_state["structured_args"] = {
                    "scheme_id": "00000000-0000-4000-8000-000000009999",
                    "scheme_name": "销售月度绩效方案",
                    "department_id": "00000000-0000-4000-8000-000000008888",
                    "department_name": "销售一部",
                    "max_score": 85,
                    "explanation": "按名称回退命中方案与部门",
                    "unresolved": [],
                }
                r_filter_fallback = client.post(
                    "/api/v1/tenant/ai/list-filter",
                    headers=_auth(mgr_s1_tok),
                    json={"page_key": "assessments.results", "query": "销售一部销售月度绩效方案 85 分以下"},
                )
                assert r_filter_fallback.status_code == 200, r_filter_fallback.text
                fb_body = r_filter_fallback.json()
                assert fb_body["filter"]["scheme_id"] == scheme_id
                assert fb_body["filter"]["department_id"] == str(sales1_dept)
                assert fb_body["filter"]["max_score"] == 85.0
                assert fb_body["unresolved"] == []

                # 模型越权臆造范围外财务部 ID -> 服务端再校验器剔除并写入 unresolved
                mode_state["structured_args"] = {
                    "department_id": str(finance_dept),
                    "min_score": 60,
                    "explanation": "尝试筛选财务部 60 分以上",
                    "unresolved": [],
                }
                r_filter_oob = client.post(
                    "/api/v1/tenant/ai/list-filter",
                    headers=_auth(mgr_s1_tok),
                    json={"page_key": "assessments.results", "query": "财务部 60 分以上"},
                )
                assert r_filter_oob.status_code == 200, r_filter_oob.text
                oob_body = r_filter_oob.json()
                assert "department_id" not in oob_body["filter"]
                assert oob_body["filter"]["min_score"] == 60.0
                assert any("部门" in item for item in oob_body["unresolved"])

                # 无 assessment:result:read 权限 -> 403 且零模型调用
                calls_before = len(model_calls)
                r_filter_denied = client.post(
                    "/api/v1/tenant/ai/list-filter",
                    headers=_auth(no_perm_tok),
                    json={"page_key": "assessments.results", "query": "销售一部 80 分以下"},
                )
                assert r_filter_denied.status_code == 403, r_filter_denied.text
                assert r_filter_denied.json()["code"] == ErrorCode.PERMISSION_DENIED.value
                assert len(model_calls) == calls_before

                # ===========================================================
                # 场景 B：@ai_record_summary("assessments.result")
                # ===========================================================
                model_calls.clear()
                mode_state["mode"] = "page"
                mode_state["structured_args"] = {
                    "summary_markdown": (
                        "### 考核结果解读\n- **员工 #1** 在销售一部 2026-11 综合表现优异，销售额达成率触发封顶规则。"
                    )
                }
                r_sum = client.post(
                    "/api/v1/tenant/ai/record-summary",
                    headers=_auth(mgr_s1_tok),
                    json={"page_key": "assessments.result", "target": {"record_id": s1_high_res_id}},
                )
                assert r_sum.status_code == 200, r_sum.text
                sum_body = r_sum.json()
                assert sum_body["record_count"] == 1
                assert "员工 #1" in sum_body["summary_markdown"]

                # 校验发往模型的单条摘要载荷：含「员工 #1」、分数、部门与计算步骤，且零工号/姓名/手机号
                assert len(model_calls) == 1
                summary_prompt = model_calls[-1]["messages"]
                assert "员工 #1" in summary_prompt
                assert "销售一部" in summary_prompt
                assert "calculation_steps" in summary_prompt
                assert "output_value" in summary_prompt
                # 计算步骤的中文说明会拼接原始输入，不外发
                assert '"description"' not in summary_prompt
                for pii in all_pii_tokens:
                    assert pii not in summary_prompt

                # 范围外（财务部结果）-> 404 且零模型调用
                calls_before = len(model_calls)
                r_sum_oob = client.post(
                    "/api/v1/tenant/ai/record-summary",
                    headers=_auth(mgr_s1_tok),
                    json={"page_key": "assessments.result", "target": {"record_id": fin_res_id}},
                )
                assert r_sum_oob.status_code == 404, r_sum_oob.text
                assert len(model_calls) == calls_before

                # 跨租户（租户 B 管理员访问租户 A 结果）-> 404 且零模型调用
                r_sum_xtenant = client.post(
                    "/api/v1/tenant/ai/record-summary",
                    headers=_auth(tb_admin_tok),
                    json={"page_key": "assessments.result", "target": {"record_id": s1_high_res_id}},
                )
                assert r_sum_xtenant.status_code == 404, r_sum_xtenant.text
                assert len(model_calls) == calls_before

                # 无权限 -> 403 且零模型调用
                r_sum_denied = client.post(
                    "/api/v1/tenant/ai/record-summary",
                    headers=_auth(no_perm_tok),
                    json={"page_key": "assessments.result", "target": {"record_id": s1_high_res_id}},
                )
                assert r_sum_denied.status_code == 403, r_sum_denied.text
                assert len(model_calls) == calls_before

                # 调岗后历史固化部门隔离：将 EMP-S1-101 调往财务部，财务部经理仍不可摘要其历史销售一部结果
                async def _transfer_s1_high_to_finance() -> None:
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
                                .where(Employee.id == seeded["s1_high"][0])
                                .values(primary_department_id=finance_dept)
                            )
                            await t_s.execute(update(PolicyVersion).values(version=PolicyVersion.version + 1))
                    finally:
                        await pool.dispose_all()
                        await p_eng.dispose()

                asyncio.run(_transfer_s1_high_to_finance())

                r_sum_fin_post_transfer = client.post(
                    "/api/v1/tenant/ai/record-summary",
                    headers=_auth(mgr_fin_tok),
                    json={"page_key": "assessments.result", "target": {"record_id": s1_high_res_id}},
                )
                assert r_sum_fin_post_transfer.status_code == 404, r_sum_fin_post_transfer.text
                assert len(model_calls) == calls_before

                # 原部门经理仍可对调岗前历史结果生成摘要
                r_sum_s1_post_transfer = client.post(
                    "/api/v1/tenant/ai/record-summary",
                    headers=_auth(mgr_s1_tok),
                    json={"page_key": "assessments.result", "target": {"record_id": s1_high_res_id}},
                )
                assert r_sum_s1_post_transfer.status_code == 200, r_sum_s1_post_transfer.text

                # ===========================================================
                # 场景 C：TestModel 验证工具权限装配（无 assessment:result:read 不装配两项考核工具）
                # ===========================================================
                mode_state["use_test_model"] = True
                conv_no_perm = client.post("/api/v1/tenant/ai/conversations", headers=_auth(no_perm_tok)).json()[
                    "conversation_id"
                ]
                r_chat_no_perm = client.post(
                    f"/api/v1/tenant/ai/conversations/{conv_no_perm}/chat",
                    headers=_auth(no_perm_tok),
                    json={"messages": [_ui_user_msg("这个月销售部考核怎么样")]},
                )
                assert r_chat_no_perm.status_code == 200, r_chat_no_perm.text
                tm_no_perm = mode_state["last_test_model"]
                assert isinstance(tm_no_perm, TestModel)
                assert tm_no_perm.last_model_request_parameters is not None
                no_perm_tools = {t.name for t in tm_no_perm.last_model_request_parameters.function_tools}
                assert "assessment_results_summary" not in no_perm_tools
                assert "assessment_indicator_explain" not in no_perm_tools

                conv_s1_tm = client.post("/api/v1/tenant/ai/conversations", headers=_auth(mgr_s1_tok)).json()[
                    "conversation_id"
                ]
                r_chat_s1_tm = client.post(
                    f"/api/v1/tenant/ai/conversations/{conv_s1_tm}/chat",
                    headers=_auth(mgr_s1_tok),
                    json={"messages": [_ui_user_msg("查看我的考核工具")]},
                )
                assert r_chat_s1_tm.status_code == 200, r_chat_s1_tm.text
                tm_s1 = mode_state["last_test_model"]
                assert isinstance(tm_s1, TestModel)
                assert tm_s1.last_model_request_parameters is not None
                s1_tools = {t.name for t in tm_s1.last_model_request_parameters.function_tools}
                assert "assessment_results_summary" in s1_tools
                assert "assessment_indicator_explain" in s1_tools
                mode_state["use_test_model"] = False

                # ===========================================================
                # 场景 D：只读工具 assessment_results_summary（部门 A vs 部门 B + 越界拒绝 + 零 PII）
                # ===========================================================
                mode_state["mode"] = "chat"

                # D1) 销售一部经理汇总全部可见范围 -> 仅含 2 名销售一部人员，绝不含财务部与任何工号/姓名/手机号
                model_calls.clear()
                mode_state["chat_tool_calls"] = [
                    ToolCallPart(
                        tool_name="assessment_results_summary",
                        args={"scheme": "sales_monthly_ai", "assessment_month": "2026-11"},
                        tool_call_id="tc_sum_s1",
                    )
                ]
                conv_s1 = client.post("/api/v1/tenant/ai/conversations", headers=_auth(mgr_s1_tok)).json()[
                    "conversation_id"
                ]
                r_s1_sum = client.post(
                    f"/api/v1/tenant/ai/conversations/{conv_s1}/chat",
                    headers=_auth(mgr_s1_tok),
                    json={"messages": [_ui_user_msg("2026-11 销售一部考核情况怎么样")]},
                )
                assert r_s1_sum.status_code == 200, r_s1_sum.text
                s1_events = _parse_sse_events(r_s1_sum.text)
                tool_out_evt = next(
                    (e for e in s1_events if e.get("type") == "tool-output-available"),
                    None,
                )
                assert tool_out_evt is not None, s1_events
                s1_output = tool_out_evt["output"]
                assert s1_output["participant_count"] == 2
                assert len(s1_output["department_averages"]) == 1
                assert s1_output["department_averages"][0]["department_name"] == "销售一部"
                assert [b["band_label"] for b in s1_output["score_bands"]] == [
                    "10 分以下",
                    "10–19 分",
                    "20–29 分",
                    "30–39 分",
                    "40–49 分",
                    "50–59 分",
                    "60–69 分",
                    "70–79 分",
                    "80–89 分",
                    "90–100 分",
                    "100 分以上",
                ]
                assert sum(b["count"] for b in s1_output["score_bands"]) == 2
                assert len(s1_output["metric_averages"]) == len(formula.metrics)
                assert [m["metric_code"] for m in s1_output["metric_averages"]] == [m.code for m in formula.metrics]
                assert [s["employee_label"] for s in s1_output["top_samples"]] == ["员工 #1", "员工 #2"]
                assert "财务部" not in json.dumps(s1_output, ensure_ascii=False)

                # 校验进入模型的完整工具返回文本零工号/姓名/手机号、零财务部数据
                assert len(model_calls) >= 2
                second_turn_payload = model_calls[-1]["messages"]
                assert "员工 #1" in second_turn_payload
                assert "财务部" not in second_turn_payload
                for pii in all_pii_tokens:
                    assert pii not in second_turn_payload

                # D2) 销售一部经理越界指定财务部 -> 工具返回「无权限或不存在」，零财务部数据泄露
                model_calls.clear()
                mode_state["chat_tool_calls"] = [
                    ToolCallPart(
                        tool_name="assessment_results_summary",
                        args={"scheme": "sales_monthly_ai", "assessment_month": "2026-11", "department": "财务部"},
                        tool_call_id="tc_sum_s1_oob",
                    )
                ]
                conv_s1_oob = client.post("/api/v1/tenant/ai/conversations", headers=_auth(mgr_s1_tok)).json()[
                    "conversation_id"
                ]
                r_s1_oob = client.post(
                    f"/api/v1/tenant/ai/conversations/{conv_s1_oob}/chat",
                    headers=_auth(mgr_s1_tok),
                    json={"messages": [_ui_user_msg("查财务部考核汇总")]},
                )
                assert r_s1_oob.status_code == 200, r_s1_oob.text
                oob_evt = next(e for e in _parse_sse_events(r_s1_oob.text) if e.get("type") == "tool-output-available")
                assert oob_evt["output"] == "无权限或不存在"

                # D3) 财务部经理汇总 -> 仅含财务部 1 名员工（不含调岗进来的 EMP-S1-101，因为其历史固化部门是销售一部！）
                model_calls.clear()
                mode_state["chat_tool_calls"] = [
                    ToolCallPart(
                        tool_name="assessment_results_summary",
                        args={"scheme": "sales_monthly_ai", "assessment_month": "2026-11"},
                        tool_call_id="tc_sum_fin",
                    )
                ]
                conv_fin = client.post("/api/v1/tenant/ai/conversations", headers=_auth(mgr_fin_tok)).json()[
                    "conversation_id"
                ]
                r_fin_sum = client.post(
                    f"/api/v1/tenant/ai/conversations/{conv_fin}/chat",
                    headers=_auth(mgr_fin_tok),
                    json={"messages": [_ui_user_msg("查 2026-11 部门考核汇总")]},
                )
                assert r_fin_sum.status_code == 200, r_fin_sum.text
                fin_evt = next(e for e in _parse_sse_events(r_fin_sum.text) if e.get("type") == "tool-output-available")
                fin_output = fin_evt["output"]
                assert fin_output["participant_count"] == 1
                assert [d["department_name"] for d in fin_output["department_averages"]] == ["财务部"]
                assert "销售一部" not in json.dumps(fin_output, ensure_ascii=False)
                for pii in all_pii_tokens:
                    assert pii not in model_calls[-1]["messages"]

                # ===========================================================
                # 场景 E：只读工具 assessment_indicator_explain（公式解释 + 越域/跨租户隔离）
                # ===========================================================
                first_metric = formula.metrics[0]
                model_calls.clear()
                mode_state["chat_tool_calls"] = [
                    ToolCallPart(
                        tool_name="assessment_indicator_explain",
                        args={
                            "scheme": "sales_monthly_ai",
                            "indicator": first_metric.name,
                            "assessment_month": "2026-11",
                        },
                        tool_call_id="tc_ind_s1",
                    )
                ]
                conv_ind = client.post("/api/v1/tenant/ai/conversations", headers=_auth(mgr_s1_tok)).json()[
                    "conversation_id"
                ]
                r_ind = client.post(
                    f"/api/v1/tenant/ai/conversations/{conv_ind}/chat",
                    headers=_auth(mgr_s1_tok),
                    json={"messages": [_ui_user_msg(f"请解释指标「{first_metric.name}」是怎么算的")]},
                )
                assert r_ind.status_code == 200, r_ind.text
                ind_evt = next(e for e in _parse_sse_events(r_ind.text) if e.get("type") == "tool-output-available")
                ind_out = ind_evt["output"]
                assert ind_out["scheme_code"] == "sales_monthly_ai"
                assert ind_out["metric_code"] == first_metric.code
                assert ind_out["metric_name"] == first_metric.name
                assert ind_out["weight"] == first_metric.weight
                assert len(ind_out["steps"]) == len(first_metric.steps)
                assert ind_out["total_score_rule"]
                for pii in all_pii_tokens:
                    assert pii not in model_calls[-1]["messages"]

                # E2) 销售一部经理请求解释财务部专属方案指标 -> 「无权限或不存在」
                mode_state["chat_tool_calls"] = [
                    ToolCallPart(
                        tool_name="assessment_indicator_explain",
                        args={"scheme": "finance_only_ai", "indicator": first_metric.code},
                        tool_call_id="tc_ind_s1_oob",
                    )
                ]
                conv_ind_oob = client.post("/api/v1/tenant/ai/conversations", headers=_auth(mgr_s1_tok)).json()[
                    "conversation_id"
                ]
                r_ind_oob = client.post(
                    f"/api/v1/tenant/ai/conversations/{conv_ind_oob}/chat",
                    headers=_auth(mgr_s1_tok),
                    json={"messages": [_ui_user_msg("解释财务专属方案的指标")]},
                )
                assert r_ind_oob.status_code == 200, r_ind_oob.text
                ind_oob_evt = next(
                    e for e in _parse_sse_events(r_ind_oob.text) if e.get("type") == "tool-output-available"
                )
                assert ind_oob_evt["output"] == "无权限或不存在"

                # E3) 租户 B 管理员跨租户请求解释租户 A 方案指标 -> 「无权限或不存在」
                mode_state["chat_tool_calls"] = [
                    ToolCallPart(
                        tool_name="assessment_indicator_explain",
                        args={"scheme": "sales_monthly_ai", "indicator": first_metric.code},
                        tool_call_id="tc_ind_xtenant",
                    )
                ]
                conv_tb = client.post("/api/v1/tenant/ai/conversations", headers=_auth(tb_admin_tok)).json()[
                    "conversation_id"
                ]
                r_ind_tb = client.post(
                    f"/api/v1/tenant/ai/conversations/{conv_tb}/chat",
                    headers=_auth(tb_admin_tok),
                    json={"messages": [_ui_user_msg("解释 sales_monthly_ai 指标")]},
                )
                assert r_ind_tb.status_code == 200, r_ind_tb.text
                ind_tb_evt = next(
                    e for e in _parse_sse_events(r_ind_tb.text) if e.get("type") == "tool-output-available"
                )
                assert ind_tb_evt["output"] == "无权限或不存在"

                # E4) 多可见方案省略 scheme：遍历全部可见方案（不局限于字母序首个方案），
                # 唯一命中返回解释，多方案重名返回 VALIDATION_FAILED
                second_formula_dict = formula.model_dump(mode="json")
                second_formula_dict["formula_code"] = "sales_extra_ai"
                second_formula_dict["name"] = "A类销售拓展专项方案"
                second_formula_dict["metrics"] = [
                    second_formula_dict["metrics"][0],
                    {
                        **second_formula_dict["metrics"][0],
                        "code": "expansion_sla",
                        "name": "拓展响应时效",
                        "weight": 0.4,
                    },
                ]
                second_formula_dict["metrics"][0] = {**second_formula_dict["metrics"][0], "weight": 0.6}
                r_second_scheme = client.post(
                    "/api/v1/tenant/assessments/schemes",
                    headers=admin_headers,
                    json={
                        "code": "sales_extra_ai",
                        "name": "A类销售拓展专项方案",
                        "department_id": str(sales1_dept),
                        "default_data_source_id": ds_id,
                    },
                )
                assert r_second_scheme.status_code == 201, r_second_scheme.text
                second_scheme_id = r_second_scheme.json()["id"]
                r_second_ver = client.post(
                    f"/api/v1/tenant/assessments/schemes/{second_scheme_id}/versions",
                    headers=admin_headers,
                    json={"effective_month": "2026-11", "formula_definition": second_formula_dict},
                )
                assert r_second_ver.status_code == 201, r_second_ver.text
                second_ver_id = UUID(r_second_ver.json()["id"])

                async def _publish_second_formula() -> None:
                    p_eng = create_platform_engine(p_url)
                    p_fac = create_platform_session_factory(p_eng)
                    pool = TenantEnginePool()
                    try:
                        async with (
                            p_fac() as p_s,
                            open_tenant_session(ta.tenant_id, platform_session=p_s, engine_pool=pool) as t_s,
                        ):
                            ver2 = (
                                await t_s.execute(
                                    select(AssessmentFormulaVersion).where(AssessmentFormulaVersion.id == second_ver_id)
                                )
                            ).scalar_one()
                            ver2.status = AssessmentFormulaVersionStatus.PUBLISHED.value
                            ver2.confirmed_metric_codes = [m["code"] for m in second_formula_dict["metrics"]]
                            ver2.trial_passed = True
                            ver2.trial_passed_hash = ver2.definition_hash
                            ver2.published_at = now
                            ver2.published_approval_id = uuid4()
                            await t_s.commit()
                    finally:
                        await pool.dispose_all()
                        await p_eng.dispose()

                asyncio.run(_publish_second_formula())

                # 仅存在于字母序靠后的「销售月度绩效方案」的指标（formula.metrics[1]）省略 scheme 时仍能唯一命中
                second_only_metric = formula.metrics[1]
                model_calls.clear()
                mode_state["chat_tool_calls"] = [
                    ToolCallPart(
                        tool_name="assessment_indicator_explain",
                        args={"indicator": second_only_metric.code, "assessment_month": "2026-11"},
                        tool_call_id="tc_ind_multi_unique",
                    )
                ]
                conv_multi_u = client.post("/api/v1/tenant/ai/conversations", headers=_auth(mgr_s1_tok)).json()[
                    "conversation_id"
                ]
                r_ind_mu = client.post(
                    f"/api/v1/tenant/ai/conversations/{conv_multi_u}/chat",
                    headers=_auth(mgr_s1_tok),
                    json={"messages": [_ui_user_msg(f"解释 {second_only_metric.code}")]},
                )
                assert r_ind_mu.status_code == 200, r_ind_mu.text
                ind_mu_evt = next(
                    e for e in _parse_sse_events(r_ind_mu.text) if e.get("type") == "tool-output-available"
                )
                assert ind_mu_evt["output"]["scheme_code"] == "sales_monthly_ai"
                assert ind_mu_evt["output"]["metric_code"] == second_only_metric.code

                # 两个可见方案均有同名指标（first_metric.code）且省略 scheme ->
                # 触发 VALIDATION_FAILED 提示列出两个方案名
                model_calls.clear()
                mode_state["chat_tool_calls"] = [
                    ToolCallPart(
                        tool_name="assessment_indicator_explain",
                        args={"indicator": first_metric.code, "assessment_month": "2026-11"},
                        tool_call_id="tc_ind_multi_ambig",
                    )
                ]
                conv_multi_a = client.post("/api/v1/tenant/ai/conversations", headers=_auth(mgr_s1_tok)).json()[
                    "conversation_id"
                ]
                r_ind_ma = client.post(
                    f"/api/v1/tenant/ai/conversations/{conv_multi_a}/chat",
                    headers=_auth(mgr_s1_tok),
                    json={"messages": [_ui_user_msg(f"解释 {first_metric.code}")]},
                )
                assert r_ind_ma.status_code == 200, r_ind_ma.text
                retry_messages = "\n".join(str(c["messages"]) for c in model_calls)
                assert "A类销售拓展专项方案" in retry_messages
                assert "销售月度绩效方案" in retry_messages
                assert "请指定具体考核方案" in retry_messages
        finally:
            asyncio.run(cleanup_golden_sample(sample))
