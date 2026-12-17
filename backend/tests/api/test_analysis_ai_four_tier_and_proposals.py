"""P1-08 (#315) 纯文件与授权库表可核查 AI 提案、四档模型数据访问与主备重验端到端验收。"""

import asyncio
import base64
import re
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from fastapi.testclient import TestClient
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models import Model
from pydantic_ai.models.function import AgentInfo
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from app.ai.gateway import ResolvedModelTarget
from app.ai.providers import build_provider_key_aad
from app.ai.quota import shanghai_month_start
from app.core.ai_deps import get_ai_inner_model_builder
from app.core.secret_box import SecretBox
from app.core.security import hash_password
from app.db.ai_enums import AiProviderCode, AiScene
from app.db.platform.accounts import PlatformAccount, PlatformAdmin, PlatformAdminStatus
from app.db.platform.ai import AiModel, AiPlatformSceneRoute, AiProvider, AiQuotaMonth
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.tenant.ai import AiRun
from app.db.tenant.analysis import AnalysisCanvas, AnalysisDraft
from app.db.tenant.audit import TenantAuditEvent, TenantAuditOutcome
from app.db.tenant.employees import Employee
from app.main import create_app
from tests.ai_overrides import set_ai_override
from tests.api.test_ai_chat_confirmations_and_retention_api import (
    _auth,
    _build_settings,
    _login_tenant,
    _make_streaming_model,
    _parse_sse_events,
    _seed_ai_chat_route,
)
from tests.api.test_analysis_chat import ANALYSIS, CHAT, set_tenant_model_tier_grants
from tests.api.test_data_sources import _temporary_external_pg_db
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import GOLDEN_ACCOUNT_PASSWORD, build_golden_sample, cleanup_golden_sample


def _b64(raw: str) -> str:
    return base64.b64encode(raw.encode("utf-8")).decode("ascii")


async def _seed_primary_and_backup_ai_route(
    db_url: str,
    *,
    enc_key: str,
) -> tuple[UUID, UUID]:
    """在平台库中初始化主模型 + 备选模型并绑定到全部 AI 场景路由。"""
    box = SecretBox(enc_key)
    engine = create_platform_engine(db_url)
    factory = create_platform_session_factory(engine)
    try:
        async with factory() as s, s.begin():
            adm = PlatformAccount(
                id=uuid4(),
                username=f"p108_padmin_{uuid4().hex[:6]}",
                display_name="平台管理员",
                email=f"p108_{uuid4().hex[:6]}@example.com",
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
                        "sk-test-primary-key-1234",
                        aad=build_provider_key_aad(AiProviderCode.DEEPSEEK, tenant_id=None),
                    ),
                    key_last4="1234",
                    version=1,
                    updated_by_account_id=adm.id,
                )
            )
            s.add(
                AiProvider(
                    provider_code=AiProviderCode.DASHSCOPE_CN,
                    enabled=True,
                    api_key_ciphertext=box.encrypt(
                        "sk-test-backup-key-5678",
                        aad=build_provider_key_aad(AiProviderCode.DASHSCOPE_CN, tenant_id=None),
                    ),
                    key_last4="5678",
                    version=1,
                    updated_by_account_id=adm.id,
                )
            )
            primary = AiModel(
                provider_code=AiProviderCode.DEEPSEEK,
                model_name="deepseek-chat",
                display_name="DeepSeek 主模型",
                input_price_per_million=Decimal("2.0"),
                output_price_per_million=Decimal("8.0"),
                enabled=True,
                version=1,
                updated_by_account_id=adm.id,
            )
            backup = AiModel(
                provider_code=AiProviderCode.DASHSCOPE_CN,
                model_name="qwen-plus",
                display_name="通义备选模型",
                input_price_per_million=Decimal("2.0"),
                output_price_per_million=Decimal("8.0"),
                enabled=True,
                version=1,
                updated_by_account_id=adm.id,
            )
            s.add_all([primary, backup])
            await s.flush()
            for scene in AiScene:
                s.add(
                    AiPlatformSceneRoute(
                        scene=scene,
                        primary_model_id=primary.id,
                        backup_model_id=backup.id,
                        prompt_version="v1",
                        version=1,
                        updated_by_account_id=adm.id,
                    )
                )
            return primary.id, backup.id
    finally:
        await engine.dispose()


def _get_employee_id_by_account(tenant_engine: sa.Engine, account_id: UUID) -> UUID:
    with tenant_engine.connect() as conn:
        return conn.execute(select(Employee.id).where(Employee.account_id == account_id)).scalar_one()


def test_pure_file_field_bound_proposal_and_upstream_invalidation(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """纯文件画布仅绑定已批准文件列生成字段绑定提案，绝不触碰后台无关数据集；上游变更后旧提案标过期拒静默应用。"""
    with temporary_platform_database(platform_admin_url) as (_, url):
        sample = asyncio.run(build_golden_sample(url))
        tenant = sample.tenants["A"]
        settings = _build_settings(url, tmp_path)
        model_id = asyncio.run(_seed_ai_chat_route(url, enc_key=settings.config_encryption_key.get_secret_value()))

        captured_prompts: list[str] = []
        inject_dataset_node = False

        def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            captured_prompts.append(repr(messages))
            if info.function_tools:
                if inject_dataset_node:
                    ops: list[dict[str, Any]] = [
                        {"op": "add_node", "node": "N2", "config": {"type": "dataset", "dataset": "D1"}},
                    ]
                else:
                    ops = [
                        {
                            "op": "add_node",
                            "node": "N2",
                            "config": {
                                "type": "aggregate",
                                "groups": ["F1"],
                                "operation": "avg",
                                "column": "F2",
                            },
                        },
                        {"op": "add_edge", "source": "N1", "target": "N2"},
                        {
                            "op": "add_node",
                            "node": "N3",
                            "config": {
                                "type": "chart",
                                "chart_type": "bar",
                                "axis": "F1",
                                "measures": ["M1"],
                            },
                        },
                        {"op": "add_edge", "source": "N2", "target": "N3"},
                    ]
                return ModelResponse(parts=[ToolCallPart("analysis_propose", {"operations": ops})])
            return ModelResponse(parts=[TextPart("field_bar")])

        app = create_app(settings=settings)
        set_ai_override(
            app, get_ai_inner_model_builder, lambda _target, _timeout: (_make_streaming_model(respond), None)
        )
        try:
            with TestClient(app) as client:
                admin_headers = _auth(
                    _login_tenant(
                        client,
                        username=tenant.initial_admin_username,
                        password=GOLDEN_ACCOUNT_PASSWORD,
                        tenant_id=tenant.tenant_id,
                    )
                )
                set_tenant_model_tier_grants(client, admin_headers, {model_id: "summary"})
                # 后台预先存在一个无关的部门数据集，验证纯文件提案绝不会误选或触碰它。
                unrelated = client.post(
                    f"{ANALYSIS}/datasets",
                    headers=admin_headers,
                    json={"name": "后台保密部门表", "definition": {"kind": "departments"}},
                )
                assert unrelated.status_code == 200, unrelated.text
                unrelated_id = str(unrelated.json()["id"])

                # 授予普通用户王芳画布权限与 AI 权限，但不授予 analysis:dataset:read。
                t_engine = create_engine(make_url(url).set(database=tenant.database_name), poolclass=NullPool)
                with t_engine.begin() as db:
                    db.execute(
                        text(
                            "DELETE FROM role_permissions "
                            "WHERE role_id = :role AND permission_code = 'analysis:dataset:read'"
                        ),
                        {"role": tenant.roles["dept_manager"]},
                    )
                    for perm in ("analysis:canvas:read", "analysis:canvas:manage", "ai:assistant:use"):
                        db.execute(
                            text(
                                "INSERT INTO role_permissions(role_id, permission_code) "
                                "VALUES (:role, :code) ON CONFLICT DO NOTHING"
                            ),
                            {"role": tenant.roles["dept_manager"], "code": perm},
                        )

                wf_headers = _auth(
                    _login_tenant(
                        client,
                        username=sample.accounts["王芳"].username,
                        password=GOLDEN_ACCOUNT_PASSWORD,
                        tenant_id=tenant.tenant_id,
                    )
                )

                conv = client.post(CHAT, headers=wf_headers, json={})
                assert conv.status_code == 201, conv.text
                cid = conv.json()["conversation_id"]
                chat_url = f"{CHAT}/{cid}/chat"
                review_url = f"{ANALYSIS}/proposals/{cid}"

                workspace_id = str(uuid4())
                revision_id = str(uuid4())
                excel_base: dict[str, Any] = {
                    "dataset_id": None,
                    "source_node_id": "file",
                    "workspace_id": workspace_id,
                    "revision": revision_id,
                    "turn_id": str(uuid4()),
                    "anchor": "file",
                    "anchor_port": "output",
                    "draft": {
                        "dataset_versions": {},
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "file",
                                    "type": "excel",
                                    "config_version": 1,
                                    "config": {"columns": {"brand": "dimension", "price": "measure"}},
                                }
                            ],
                            "edges": [],
                        },
                    },
                }

                # 1. 纯文件字段绑定提案：按 brand 统计 price 平均值并画柱状图。
                resp = client.post(
                    chat_url,
                    headers=wf_headers,
                    json={"question": "按 brand 统计 price 平均值并画柱状图", "proposal": excel_base},
                )
                assert resp.status_code == 200, resp.text
                events = _parse_sse_events(resp.text)
                proposal_events = [e for e in events if e.get("type") == "data-analysis-proposal"]
                assert len(proposal_events) == 1, events
                p_data = proposal_events[0]["data"]
                assert p_data["effective_model_access_level"] == "schema"
                assert p_data["used_model_id"] == str(model_id)
                assert len(p_data["field_bindings"]) >= 2
                assert all(
                    b["source_kind"] == "excel" and b["source_node_id"] == "file" for b in p_data["field_bindings"]
                )
                # 模型上下文绝不能包含后台无关数据集名称或编号。
                assert unrelated_id not in repr(captured_prompts)
                assert "后台保密部门表" not in repr(captured_prompts)

                # 2. inspect 校验提案结构、绑定信息与非过期状态。
                inspect = client.post(review_url, headers=wf_headers, json={"action": "inspect", "base": excel_base})
                assert inspect.status_code == 200, inspect.text
                item = inspect.json()
                assert item["state"] == "ready"
                assert item["stale"] is False
                assert item["effective_model_access_level"] == "schema"
                assert item["used_model_id"] == str(model_id)
                agg = next(n for n in item["candidate"]["nodes"] if n["type"] == "aggregate")
                assert agg["config"]["groups"] == ["brand"]
                assert agg["config"]["measures"][0]["op"] == "avg"
                assert agg["config"]["measures"][0]["column"] == "price"
                chart = next(n for n in item["candidate"]["nodes"] if n["type"] == "chart")
                assert chart["config"]["axis"] == "brand"

                # 3. 未变更的原始基线正常 accept -> applied_local。
                decision_id = str(uuid4())
                accepted = client.post(
                    review_url,
                    headers=wf_headers,
                    json={
                        "action": "accept",
                        "base": excel_base,
                        "proposal_id": item["proposal_id"],
                        "decision_id": decision_id,
                    },
                )
                assert accepted.status_code == 200, accepted.text
                assert accepted.json()["state"] == "accepted"
                applied = client.post(
                    review_url,
                    headers=wf_headers,
                    json={
                        "action": "applied_local",
                        "base": excel_base,
                        "proposal_id": item["proposal_id"],
                        "decision_id": decision_id,
                    },
                )
                assert applied.status_code == 200, applied.text
                assert applied.json()["state"] == "applied_local"

                # 4. 生成第二份纯文件提案后修改上游本地文件列结构：旧提案立刻标 stale=True 且拒绝静默应用。
                excel_base_2 = {**excel_base, "turn_id": str(uuid4())}
                resp_2 = client.post(
                    chat_url,
                    headers=wf_headers,
                    json={"question": "按 brand 统计 price 平均值并画柱状图", "proposal": excel_base_2},
                )
                assert resp_2.status_code == 200, resp_2.text
                prop2_id = next(
                    e["data"]["proposal_id"]
                    for e in _parse_sse_events(resp_2.text)
                    if e.get("type") == "data-analysis-proposal"
                )
                changed_base = {
                    **excel_base_2,
                    "revision": str(uuid4()),
                    "draft": {
                        "dataset_versions": {},
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "file",
                                    "type": "excel",
                                    "config_version": 1,
                                    "config": {"columns": {"category": "dimension", "price": "measure"}},
                                }
                            ],
                            "edges": [],
                        },
                    },
                }
                stale_inspect = client.post(
                    review_url, headers=wf_headers, json={"action": "inspect", "base": changed_base}
                )
                assert stale_inspect.status_code == 200, stale_inspect.text
                assert stale_inspect.json()["state"] == "conflict"
                assert stale_inspect.json()["stale"] is True
                assert stale_inspect.json()["stale_reason"]
                assert stale_inspect.json()["candidate"] is None

                stale_accept = client.post(
                    review_url,
                    headers=wf_headers,
                    json={
                        "action": "accept",
                        "base": changed_base,
                        "proposal_id": prop2_id,
                        "decision_id": str(uuid4()),
                    },
                )
                assert stale_accept.status_code == 409, stale_accept.text
                assert stale_accept.json()["code"] == "OBJECT_VERSION_CONFLICT"

                # 5. 试图在纯文件画布注入后端 dataset 节点时必须拒绝，不产出非法提案。
                inject_dataset_node = True
                bad_base = {**excel_base, "turn_id": str(uuid4())}
                bad_resp = client.post(
                    chat_url,
                    headers=wf_headers,
                    json={"question": "按 brand 统计 price 平均值并画柱状图", "proposal": bad_base},
                )
                assert bad_resp.status_code == 200, bad_resp.text
                assert "data-analysis-proposal" not in bad_resp.text
        finally:
            asyncio.run(cleanup_golden_sample(sample))


def test_authorized_external_table_field_bindings_hidden_columns_and_clarification(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """授权无部门外部表按可见白名单生成字段绑定提案；隐藏列、缺维度与门店覆盖率缺分母强制澄清且零模型调用。"""
    with (
        temporary_platform_database(platform_admin_url) as (_, url),
        _temporary_external_pg_db(
            platform_admin_url,
            db_name=f"ext_p108_q_{uuid4().hex[:8]}",
            init_sql=[
                (
                    "CREATE TABLE market_quotes ("
                    "brand TEXT, city TEXT, price NUMERIC, secret_cost NUMERIC, phone_raw TEXT)"
                ),
                (
                    "INSERT INTO market_quotes VALUES "
                    "('品牌甲', '华东一城', 100, 35, '13800138000'), "
                    "('品牌乙', '华东一城', 200, 70, '13900139000')"
                ),
            ],
        ) as (biz_host, biz_port, biz_db, biz_user, biz_pass),
    ):
        sample = asyncio.run(build_golden_sample(url))
        tenant = sample.tenants["A"]
        settings = _build_settings(url, tmp_path)
        model_id = asyncio.run(_seed_ai_chat_route(url, enc_key=settings.config_encryption_key.get_secret_value()))

        model_requests: list[str] = []

        def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            raw_prompt = repr(messages)
            model_requests.append(raw_prompt)
            if info.function_tools:
                g_match = re.search(r"D1\.(F\d+)", raw_prompt)
                m_match = re.search(r"column 必须为 D1\.(F\d+)", raw_prompt)
                group_ref = g_match.group(1) if g_match else "F1"
                measure_ref = m_match.group(1) if m_match else "F3"
                return ModelResponse(
                    parts=[
                        ToolCallPart(
                            "analysis_propose",
                            {
                                "operations": [
                                    {
                                        "op": "add_node",
                                        "node": "N2",
                                        "config": {
                                            "type": "aggregate",
                                            "groups": [group_ref],
                                            "operation": "avg",
                                            "column": measure_ref,
                                        },
                                    },
                                    {"op": "add_edge", "source": "N1", "target": "N2"},
                                    {
                                        "op": "add_node",
                                        "node": "N3",
                                        "config": {
                                            "type": "chart",
                                            "chart_type": "bar",
                                            "axis": group_ref,
                                            "measures": ["M1"],
                                        },
                                    },
                                    {"op": "add_edge", "source": "N2", "target": "N3"},
                                ]
                            },
                        )
                    ]
                )
            return ModelResponse(parts=[TextPart("field_bar")])

        app = create_app(settings=settings)
        set_ai_override(
            app, get_ai_inner_model_builder, lambda _target, _timeout: (_make_streaming_model(respond), None)
        )
        try:
            with TestClient(app) as client:
                admin_headers = _auth(
                    _login_tenant(
                        client,
                        username=tenant.initial_admin_username,
                        password=GOLDEN_ACCOUNT_PASSWORD,
                        tenant_id=tenant.tenant_id,
                    )
                )
                set_tenant_model_tier_grants(client, admin_headers, {model_id: "summary"})
                ds_src = client.post(
                    "/api/v1/tenant/data-sources",
                    headers=admin_headers,
                    json={
                        "code": "market_quotes_ro",
                        "name": "市场外部库",
                        "db_kind": "postgresql",
                        "host": biz_host,
                        "port": biz_port,
                        "database_name": biz_db,
                        "schema_name": "public",
                        "username": biz_user,
                        "password": biz_pass,
                        "ssl_mode": "disable",
                        "allowed_tables": ["market_quotes"],
                    },
                )
                assert ds_src.status_code == 201, ds_src.text
                source_id = str(ds_src.json()["id"])

                created = client.post(
                    f"{ANALYSIS}/datasets",
                    headers=admin_headers,
                    json={
                        "name": "门店市场报价表",
                        "definition": {
                            "kind": "external",
                            "external": {
                                "source_id": source_id,
                                "table": "market_quotes",
                                "person_related": False,
                                "columns": {
                                    "brand": "dimension",
                                    "city": "dimension",
                                    "price": "measure",
                                    "secret_cost": "measure",
                                    "phone_raw": "dimension",
                                },
                            },
                        },
                    },
                )
                assert created.status_code == 200, created.text
                dataset_id = str(created.json()["id"])

                # 授权王芳五级策略：隐藏 secret_cost、脱敏 phone_raw、模型访问档位 summary。
                t_engine = create_engine(make_url(url).set(database=tenant.database_name), poolclass=NullPool)
                wf_emp_id = _get_employee_id_by_account(t_engine, sample.accounts["王芳"].account_id)
                with t_engine.begin() as db:
                    for perm in (
                        "analysis:canvas:read",
                        "analysis:canvas:manage",
                        "analysis:dataset:read",
                        "ai:assistant:use",
                    ):
                        db.execute(
                            text(
                                "INSERT INTO role_permissions(role_id, permission_code) "
                                "VALUES (:role, :code) ON CONFLICT DO NOTHING"
                            ),
                            {"role": tenant.roles["dept_manager"], "code": perm},
                        )

                pol_ver = client.get(f"{ANALYSIS}/datasets/{dataset_id}/policies", headers=admin_headers).json()[
                    "version"
                ]
                put_pol = client.put(
                    f"{ANALYSIS}/datasets/{dataset_id}/policies",
                    headers=admin_headers,
                    json={
                        "version": pol_ver,
                        "policies": [
                            {
                                "project_id": None,
                                "grantee_type": "employee",
                                "grantee_id": str(wf_emp_id),
                                "effect": "allow",
                                "row_scope_mode": "all_rows",
                                "row_scope_config": {},
                                "field_policies": {
                                    "brand": "plain",
                                    "city": "plain",
                                    "price": "plain",
                                    "secret_cost": "hide",
                                    "phone_raw": "mask",
                                },
                                "allowed_operations": ["read", "run", "edit"],
                                "model_access_level": "summary",
                            }
                        ],
                    },
                )
                assert put_pol.status_code == 200, put_pol.text
                ds_version = client.get(f"{ANALYSIS}/datasets", headers=admin_headers).json()
                del ds_version
                wf_headers = _auth(
                    _login_tenant(
                        client,
                        username=sample.accounts["王芳"].username,
                        password=GOLDEN_ACCOUNT_PASSWORD,
                        tenant_id=tenant.tenant_id,
                    )
                )
                wf_items = client.get(f"{ANALYSIS}/datasets", headers=wf_headers).json()["items"]
                wf_ds = next(i for i in wf_items if i["id"] == dataset_id)

                cid = client.post(CHAT, headers=wf_headers, json={}).json()["conversation_id"]
                chat_url = f"{CHAT}/{cid}/chat"
                review_url = f"{ANALYSIS}/proposals/{cid}"

                def make_base() -> dict[str, Any]:
                    return {
                        "dataset_id": dataset_id,
                        "workspace_id": str(uuid4()),
                        "revision": str(uuid4()),
                        "turn_id": str(uuid4()),
                        "anchor": "root",
                        "anchor_port": "output",
                        "draft": {
                            "dataset_versions": {dataset_id: wf_ds["version"]},
                            "definition": {
                                "schema_version": 2,
                                "nodes": [
                                    {
                                        "id": "root",
                                        "type": "dataset",
                                        "config_version": 1,
                                        "config": {"dataset_id": dataset_id},
                                    }
                                ],
                                "edges": [],
                            },
                        },
                    }

                # 1. 合法业务维度字段绑定提案：绑定 (dataset_id, output, brand/price)，绝不泄露隐藏/脱敏列。
                base_ok = make_base()
                ok_resp = client.post(
                    chat_url,
                    headers=wf_headers,
                    json={"question": "按 brand 统计 price 平均值并画柱状图", "proposal": base_ok},
                )
                assert ok_resp.status_code == 200, ok_resp.text
                assert "data-analysis-proposal" in ok_resp.text, ok_resp.text
                assert "secret_cost" not in repr(model_requests)
                assert "13800138000" not in repr(model_requests)

                ok_review = client.post(review_url, headers=wf_headers, json={"action": "inspect", "base": base_ok})
                assert ok_review.status_code == 200, ok_review.text
                item = ok_review.json()
                assert item["state"] == "ready"
                assert item["effective_model_access_level"] == "schema"
                assert any(b["column"] == "brand" and b["dataset_id"] == dataset_id for b in item["field_bindings"])
                assert any(b["column"] == "price" and b["dataset_id"] == dataset_id for b in item["field_bindings"])

                # 2. 询问「门店覆盖率」（缺少目标门店全集分母）-> 返回结构化澄清，零模型调用，不生成伪精确提案。
                model_requests.clear()
                cov_base = make_base()
                cov_resp = client.post(
                    chat_url,
                    headers=wf_headers,
                    json={"question": "计算门店覆盖率", "proposal": cov_base},
                )
                assert cov_resp.status_code == 200, cov_resp.text
                assert model_requests == []
                cov_events = _parse_sse_events(cov_resp.text)
                clar_events = [e for e in cov_events if e.get("type") == "data-analysis-clarification"]
                assert len(clar_events) == 1, cov_events
                clar = clar_events[0]["data"]
                assert clar["status"] == "clarification_needed"
                assert clar["reason_code"] == "missing_denominator"
                assert any("分母" in q or "目标门店全集" in q for q in clar["clarification_questions"])
                assert all(e.get("type") != "data-analysis-proposal" for e in cov_events)

                # 3. 请求未授权隐藏列 secret_cost -> 返回澄清且可用字段列表绝不包含隐藏列，零模型调用。
                model_requests.clear()
                hidden_resp = client.post(
                    chat_url,
                    headers=wf_headers,
                    json={"question": "按 secret_cost 统计数量并画柱状图", "proposal": make_base()},
                )
                assert hidden_resp.status_code == 200, hidden_resp.text
                assert model_requests == []
                hidden_events = _parse_sse_events(hidden_resp.text)
                hidden_clar = next(e["data"] for e in hidden_events if e.get("type") == "data-analysis-clarification")
                assert hidden_clar["status"] == "clarification_needed"
                assert all(d["column"] != "secret_cost" for d in hidden_clar["available_dimensions"])
                assert all(e.get("type") != "data-analysis-proposal" for e in hidden_events)

                # 4. 澄清分支绝不吞掉 AppError 或跳过画布/数据集访问校验，也绝不写入 AiRun。
                canvas_resp = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=wf_headers,
                    json={"name": "澄清权限校验画布", "definition": make_base()["draft"]["definition"]},
                )
                assert canvas_resp.status_code == 200, canvas_resp.text
                canvas_id = canvas_resp.json()["id"]
                canvas_cid = client.post(CHAT, headers=wf_headers, json={"canvas_id": canvas_id}).json()[
                    "conversation_id"
                ]

                # 撤销王芳对该外部表的数据集策略授权后，无论是否带 proposal，澄清问句都必须拒绝且零新增 AiRun。
                revoke_ver = client.get(f"{ANALYSIS}/datasets/{dataset_id}/policies", headers=admin_headers).json()[
                    "version"
                ]
                revoke_resp = client.put(
                    f"{ANALYSIS}/datasets/{dataset_id}/policies",
                    headers=admin_headers,
                    json={"version": revoke_ver, "policies": []},
                )
                assert revoke_resp.status_code == 200, revoke_resp.text

                with t_engine.connect() as conn:
                    runs_before_revoke = conn.execute(select(sa.func.count(AiRun.id))).scalar_one()

                model_requests.clear()
                revoked_prop_clar = client.post(
                    chat_url,
                    headers=wf_headers,
                    json={"question": "计算门店覆盖率", "proposal": make_base()},
                )
                assert revoked_prop_clar.status_code in {403, 404}, revoked_prop_clar.text
                assert model_requests == []

                revoked_canvas_clar = client.post(
                    f"{CHAT}/{canvas_cid}/chat",
                    headers=wf_headers,
                    json={"question": "计算门店覆盖率"},
                )
                assert revoked_canvas_clar.status_code in {403, 404}, revoked_canvas_clar.text
                assert model_requests == []

                with t_engine.connect() as conn:
                    assert conn.execute(select(sa.func.count(AiRun.id))).scalar_one() == runs_before_revoke
        finally:
            asyncio.run(cleanup_golden_sample(sample))


def test_four_tier_model_access_failover_revalidation_and_revocation(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """四档模型访问交集矩阵、主备切备重验停发、事实引用与撤权失效端到端验证。"""
    with (
        temporary_platform_database(platform_admin_url) as (_, url),
        _temporary_external_pg_db(
            platform_admin_url,
            db_name=f"ext_p108_s_{uuid4().hex[:8]}",
            init_sql=[
                "CREATE TABLE market_sales (brand TEXT, price NUMERIC)",
                "INSERT INTO market_sales VALUES ('品牌A', 100), ('品牌A', 140), ('品牌B', 200)",
            ],
        ) as (biz_host, biz_port, biz_db, biz_user, biz_pass),
    ):
        sample = asyncio.run(build_golden_sample(url))
        tenant = sample.tenants["A"]
        settings = _build_settings(url, tmp_path)
        primary_id, backup_id = asyncio.run(
            _seed_primary_and_backup_ai_route(url, enc_key=settings.config_encryption_key.get_secret_value())
        )

        called_models: list[UUID] = []
        primary_fail_429 = False

        def inner_builder(target: ResolvedModelTarget, _timeout: float) -> tuple[Model, None]:
            def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
                called_models.append(target.model_id)
                if primary_fail_429 and target.model_id == primary_id:
                    raise ModelHTTPError(status_code=429, model_name="deepseek-chat")
                if info.function_tools:
                    return ModelResponse(parts=[ToolCallPart(info.function_tools[0].name, "{}")])
                if "protected_stats" in repr(messages):
                    return ModelResponse(parts=[TextPart('{"intent":"facts"}')])
                return ModelResponse(parts=[TextPart('{"intent":"graph"}')])

            return _make_streaming_model(respond), None

        app = create_app(settings=settings)
        set_ai_override(app, get_ai_inner_model_builder, inner_builder)
        try:
            with TestClient(app) as client:
                admin_headers = _auth(
                    _login_tenant(
                        client,
                        username=tenant.initial_admin_username,
                        password=GOLDEN_ACCOUNT_PASSWORD,
                        tenant_id=tenant.tenant_id,
                    )
                )
                ds_src = client.post(
                    "/api/v1/tenant/data-sources",
                    headers=admin_headers,
                    json={
                        "code": "market_sales_ro",
                        "name": "销售外部库",
                        "db_kind": "postgresql",
                        "host": biz_host,
                        "port": biz_port,
                        "database_name": biz_db,
                        "schema_name": "public",
                        "username": biz_user,
                        "password": biz_pass,
                        "ssl_mode": "disable",
                        "allowed_tables": ["market_sales"],
                    },
                )
                assert ds_src.status_code == 201, ds_src.text
                source_id = str(ds_src.json()["id"])

                created = client.post(
                    f"{ANALYSIS}/datasets",
                    headers=admin_headers,
                    json={
                        "name": "市场销售表",
                        "definition": {
                            "kind": "external",
                            "external": {
                                "source_id": source_id,
                                "table": "market_sales",
                                "person_related": False,
                                "columns": {"brand": "dimension", "price": "measure"},
                            },
                        },
                    },
                )
                assert created.status_code == 200, created.text
                dataset_id = str(created.json()["id"])

                t_engine = create_engine(make_url(url).set(database=tenant.database_name), poolclass=NullPool)
                wf_emp_id = _get_employee_id_by_account(t_engine, sample.accounts["王芳"].account_id)
                with t_engine.begin() as db:
                    for perm in (
                        "analysis:canvas:read",
                        "analysis:canvas:manage",
                        "analysis:canvas:execute",
                        "analysis:dataset:read",
                        "ai:assistant:use",
                    ):
                        db.execute(
                            text(
                                "INSERT INTO role_permissions(role_id, permission_code) "
                                "VALUES (:role, :code) ON CONFLICT DO NOTHING"
                            ),
                            {"role": tenant.roles["dept_manager"], "code": perm},
                        )

                def set_wf_policy(level: str | None) -> None:
                    pol_ver = client.get(f"{ANALYSIS}/datasets/{dataset_id}/policies", headers=admin_headers).json()[
                        "version"
                    ]
                    policies = (
                        []
                        if level is None
                        else [
                            {
                                "project_id": None,
                                "grantee_type": "employee",
                                "grantee_id": str(wf_emp_id),
                                "effect": "allow",
                                "row_scope_mode": "all_rows",
                                "row_scope_config": {},
                                "field_policies": {},
                                "allowed_operations": ["read", "run", "edit"],
                                "model_access_level": level,
                            }
                        ]
                    )
                    r = client.put(
                        f"{ANALYSIS}/datasets/{dataset_id}/policies",
                        headers=admin_headers,
                        json={"version": pol_ver, "policies": policies},
                    )
                    assert r.status_code == 200, r.text

                # 授予王芳 summary 策略并创建、执行画布以拿到受核准汇总凭据。
                set_wf_policy("summary")
                wf_headers = _auth(
                    _login_tenant(
                        client,
                        username=sample.accounts["王芳"].username,
                        password=GOLDEN_ACCOUNT_PASSWORD,
                        tenant_id=tenant.tenant_id,
                    )
                )
                canvas_resp = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=wf_headers,
                    json={
                        "name": "市场均价画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "src",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": dataset_id},
                                },
                                {
                                    "id": "agg",
                                    "type": "aggregate",
                                    "config_version": 1,
                                    "config": {
                                        "groups": ["brand"],
                                        "measures": [{"op": "avg", "column": "price", "alias": "avg_price"}],
                                    },
                                },
                            ],
                            "edges": [
                                {
                                    "id": "e1",
                                    "source": "src",
                                    "source_port": "output",
                                    "target": "agg",
                                    "target_port": "main",
                                    "ordinal": 0,
                                }
                            ],
                        },
                    },
                )
                assert canvas_resp.status_code == 200, canvas_resp.text
                canvas_id = canvas_resp.json()["id"]

                exec_resp = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/execute",
                    headers=wf_headers,
                    json={"version": 1},
                )
                assert exec_resp.status_code == 200, exec_resp.text
                evidence_token = exec_resp.json()["nodes"][1]["evidence"]
                assert evidence_token

                cid = client.post(CHAT, headers=wf_headers, json={"canvas_id": canvas_id}).json()["conversation_id"]
                chat_url = f"{CHAT}/{cid}/chat"

                # 0. 新接入主模型在未写入租户持久化授权前默认 none，必须直接 403 拒绝（0 次模型调用）并记 DENIED 审计。
                called_models.clear()
                ungranted_primary = client.post(chat_url, headers=wf_headers, json={"question": "解释当前画布结构"})
                assert ungranted_primary.status_code == 403, ungranted_primary.text
                assert ungranted_primary.json()["code"] == "PERMISSION_DENIED"
                assert called_models == []
                with t_engine.connect() as conn:
                    denied_outcome, denied_detail = conn.execute(
                        select(TenantAuditEvent.outcome, TenantAuditEvent.detail)
                        .where(TenantAuditEvent.action == "ai.analysis_egress")
                        .order_by(TenantAuditEvent.occurred_at.desc(), TenantAuditEvent.id.desc())
                        .limit(1)
                    ).one()
                    assert denied_outcome == TenantAuditOutcome.DENIED.value
                    assert denied_detail["effective_model_access_level"] == "none"

                # 通过正式租户设置接口仅授权主模型到 summary（新接入备选模型保持未授权 -> 默认 none）。
                set_tenant_model_tier_grants(client, admin_headers, {primary_id: "summary"})

                # 1. 策略为 none -> 禁止任何模型调用（403 PERMISSION_DENIED，0 次调用）。
                set_wf_policy("none")
                called_models.clear()
                denied_none = client.post(chat_url, headers=wf_headers, json={"question": "解释当前画布结构"})
                assert denied_none.status_code == 403, denied_none.text
                assert denied_none.json()["code"] == "PERMISSION_DENIED"
                assert called_models == []

                # 2. 策略为 schema -> 结构问答放行（schema），但汇总事实问答（需 summary）被 403 拒绝。
                set_wf_policy("schema")
                called_models.clear()
                ok_schema = client.post(chat_url, headers=wf_headers, json={"question": "解释当前画布结构"})
                assert ok_schema.status_code == 200, ok_schema.text
                assert called_models
                assert set(called_models) == {primary_id}

                # 重跑获取最新策略版本下的凭据（保证不是因策略版本过期失败，而是纯因档位不足）。
                exec_schema = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/execute", headers=wf_headers, json={"version": 1}
                )
                assert exec_schema.status_code == 200, exec_schema.text
                ev_schema = exec_schema.json()["nodes"][1]["evidence"]
                called_models.clear()
                denied_summary = client.post(
                    chat_url,
                    headers=wf_headers,
                    json={"question": "解读本次汇总结果", "evidence": ev_schema},
                )
                assert denied_summary.status_code == 403, denied_summary.text
                assert denied_summary.json()["code"] == "PERMISSION_DENIED"
                assert called_models == []

                # 3a. 策略为 summary + 主备切换重验：主模型已获准 summary，备选模型尚未获租户授权（默认 none）。
                # 主模型 429 切备时必须重验并立即停发，备选模型 0 次调用、释放配额且审计档位重置为 none。
                set_wf_policy("summary")
                exec_sum = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/execute", headers=wf_headers, json={"version": 1}
                )
                assert exec_sum.status_code == 200, exec_sum.text
                ev_summary = exec_sum.json()["nodes"][1]["evidence"]

                primary_fail_429 = True
                called_models.clear()
                failover_ungranted = client.post(
                    chat_url,
                    headers=wf_headers,
                    json={"question": "解读本次汇总结果", "evidence": ev_summary},
                )
                assert failover_ungranted.status_code == 200, failover_ungranted.text
                ungranted_events = _parse_sse_events(failover_ungranted.text)
                ungranted_errs = [e for e in ungranted_events if e.get("type") == "data-ai-error"]
                assert len(ungranted_errs) == 1, ungranted_events
                assert ungranted_errs[0]["data"]["code"] == "PERMISSION_DENIED"
                assert ungranted_errs[0]["data"]["detail"]["reason"] == "fallback_model_tier_insufficient"
                assert called_models == [primary_id]
                assert backup_id not in called_models
                with t_engine.connect() as conn:
                    backup_outcome, backup_detail = conn.execute(
                        select(TenantAuditEvent.outcome, TenantAuditEvent.detail)
                        .where(TenantAuditEvent.action == "ai.analysis_egress")
                        .order_by(TenantAuditEvent.occurred_at.desc(), TenantAuditEvent.id.desc())
                        .limit(1)
                    ).one()
                    assert backup_outcome == TenantAuditOutcome.DENIED.value
                    assert backup_detail["model_id"] == str(backup_id)
                    assert backup_detail["effective_model_access_level"] == "none"

                # 3b. 备选模型仅获准 schema（低于 summary）时，主模型 429 切备仍必须立即停发并释放配额。
                set_tenant_model_tier_grants(
                    client,
                    admin_headers,
                    {primary_id: "summary", backup_id: "schema"},
                )
                called_models.clear()
                failover_blocked = client.post(
                    chat_url,
                    headers=wf_headers,
                    json={"question": "解读本次汇总结果", "evidence": ev_summary},
                )
                assert failover_blocked.status_code == 200, failover_blocked.text
                blocked_events = _parse_sse_events(failover_blocked.text)
                err_events = [e for e in blocked_events if e.get("type") == "data-ai-error"]
                assert len(err_events) == 1, blocked_events
                assert err_events[0]["data"]["code"] == "PERMISSION_DENIED"
                assert err_events[0]["data"]["detail"]["reason"] == "fallback_model_tier_insufficient"
                # 主模型尝试过 1 次（429），但低档位备选模型一次也未被调用！
                assert called_models == [primary_id]
                assert backup_id not in called_models
                # 预扣配额已释放（reserved_tokens == 0）。
                p_engine = create_engine(url, poolclass=NullPool)
                with p_engine.connect() as conn:
                    reserved = conn.execute(
                        select(AiQuotaMonth.reserved_tokens).where(
                            AiQuotaMonth.tenant_id == tenant.tenant_id,
                            AiQuotaMonth.month == shanghai_month_start(datetime.now(UTC)),
                        )
                    ).scalar_one_or_none()
                    assert int(reserved or 0) == 0

                # 4. 备选模型升权到 summary 后，主模型 429 切备重验通过，返回 used_model_id=backup 与 fact_citations。
                set_tenant_model_tier_grants(
                    client,
                    admin_headers,
                    {primary_id: "summary", backup_id: "summary"},
                )
                called_models.clear()
                failover_ok = client.post(
                    chat_url,
                    headers=wf_headers,
                    json={"question": "解读本次汇总结果", "evidence": ev_summary},
                )
                assert failover_ok.status_code == 200, failover_ok.text
                ok_events = _parse_sse_events(failover_ok.text)
                answer_events = [e for e in ok_events if e.get("type") == "data-analysis-answer"]
                assert len(answer_events) == 1, ok_events
                ans = answer_events[0]["data"]
                assert ans["effective_model_access_level"] == "summary"
                assert ans["used_model_id"] == str(backup_id)
                assert len(ans["fact_citations"]) >= 2
                assert all(c["source"] and c["group_label"] and c["value"] for c in ans["fact_citations"])
                assert primary_id in called_models
                assert backup_id in called_models

                # 5. 撤权后旧 AI 依据不可复用（0 次模型调用）。
                set_wf_policy(None)
                called_models.clear()
                revoked = client.post(
                    chat_url,
                    headers=wf_headers,
                    json={"question": "解读本次汇总结果", "evidence": ev_summary},
                )
                assert revoked.status_code in {403, 404, 422}, revoked.text
                assert called_models == []
        finally:
            asyncio.run(cleanup_golden_sample(sample))


def test_quota_exhaustion_preserves_canvas_draft_audit_and_persistent_file_stale(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """持久文件追加批次后旧提案失效拒静默应用；月度配额耗尽后停止新调用但完整保留已有画布、草稿与审计记录。"""
    with temporary_platform_database(platform_admin_url) as (_, url):
        sample = asyncio.run(build_golden_sample(url))
        tenant = sample.tenants["A"]
        settings = _build_settings(url, tmp_path)
        model_id = asyncio.run(_seed_ai_chat_route(url, enc_key=settings.config_encryption_key.get_secret_value()))

        model_calls = 0

        def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            nonlocal model_calls
            raw_prompt = repr(messages)
            model_calls += 1
            if info.function_tools:
                g_match = re.search(r"D1\.(F\d+)", raw_prompt)
                m_match = re.search(r"column 必须为 D1\.(F\d+)", raw_prompt)
                group_ref = g_match.group(1) if g_match else "F1"
                measure_ref = m_match.group(1) if m_match else "F2"
                return ModelResponse(
                    parts=[
                        ToolCallPart(
                            "analysis_propose",
                            {
                                "operations": [
                                    {
                                        "op": "add_node",
                                        "node": "N2",
                                        "config": {
                                            "type": "aggregate",
                                            "groups": [group_ref],
                                            "operation": "avg",
                                            "column": measure_ref,
                                        },
                                    },
                                    {"op": "add_edge", "source": "N1", "target": "N2"},
                                ]
                            },
                        )
                    ]
                )
            return ModelResponse(parts=[TextPart("field_summary")])

        app = create_app(settings=settings)
        set_ai_override(
            app, get_ai_inner_model_builder, lambda _target, _timeout: (_make_streaming_model(respond), None)
        )
        try:
            with TestClient(app) as client:
                admin_headers = _auth(
                    _login_tenant(
                        client,
                        username=tenant.initial_admin_username,
                        password=GOLDEN_ACCOUNT_PASSWORD,
                        tenant_id=tenant.tenant_id,
                    )
                )
                set_tenant_model_tier_grants(client, admin_headers, {model_id: "summary"})
                # 1. 创建持久化文件数据集（A 批，input_version=1）并授予管理员 summary 策略。
                batch1_csv = "品牌,价格\n品牌甲,100\n品牌乙,200\n"
                file_ds = client.post(
                    f"{ANALYSIS}/datasets/file",
                    headers=admin_headers,
                    json={
                        "name": "竞品采集持久表",
                        "original_filename": "batch1.csv",
                        "batch_label": "第一批",
                        "xlsx": _b64(batch1_csv),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": [
                            {"index": 1, "name": "品牌", "kind": "dimension"},
                            {"index": 2, "name": "价格", "kind": "measure"},
                        ],
                    },
                )
                assert file_ds.status_code == 200, file_ds.text
                ds_id = str(file_ds.json()["id"])

                t_engine = create_engine(make_url(url).set(database=tenant.database_name), poolclass=NullPool)
                admin_emp_id = _get_employee_id_by_account(t_engine, tenant.initial_admin_account_id)
                pol_ver = client.get(f"{ANALYSIS}/datasets/{ds_id}/policies", headers=admin_headers).json()["version"]
                pol_put = client.put(
                    f"{ANALYSIS}/datasets/{ds_id}/policies",
                    headers=admin_headers,
                    json={
                        "version": pol_ver,
                        "policies": [
                            {
                                "project_id": None,
                                "grantee_type": "employee",
                                "grantee_id": str(admin_emp_id),
                                "effect": "allow",
                                "row_scope_mode": "all_rows",
                                "row_scope_config": {},
                                "field_policies": {},
                                "allowed_operations": ["read", "run", "edit"],
                                "model_access_level": "summary",
                            }
                        ],
                    },
                )
                assert pol_put.status_code == 200, pol_put.text
                admin_items = client.get(f"{ANALYSIS}/datasets", headers=admin_headers).json()["items"]
                ds_info = next(i for i in admin_items if i["id"] == ds_id)

                # 2. 保存正式画布与草稿，并基于第 1 批（input_version=1）生成提案。
                canvas_def = {
                    "schema_version": 2,
                    "nodes": [{"id": "root", "type": "dataset", "config_version": 1, "config": {"dataset_id": ds_id}}],
                    "edges": [],
                }
                saved_canvas = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=admin_headers,
                    json={"name": "持久文件分析画布", "definition": canvas_def},
                )
                assert saved_canvas.status_code == 200, saved_canvas.text
                workspace_id = str(uuid4())
                saved_draft = client.put(
                    f"{ANALYSIS}/draft",
                    headers=admin_headers,
                    json={
                        "canvas_id": saved_canvas.json()["id"],
                        "version": 1,
                        "dataset_versions": {ds_id: ds_info["version"]},
                        "definition": canvas_def,
                    },
                )
                assert saved_draft.status_code == 200, saved_draft.text

                cid = client.post(CHAT, headers=admin_headers, json={}).json()["conversation_id"]
                chat_url = f"{CHAT}/{cid}/chat"
                review_url = f"{ANALYSIS}/proposals/{cid}"
                base = {
                    "dataset_id": ds_id,
                    "workspace_id": workspace_id,
                    "revision": str(uuid4()),
                    "turn_id": str(uuid4()),
                    "anchor": "root",
                    "anchor_port": "output",
                    "draft": {
                        "dataset_versions": {ds_id: ds_info["version"]},
                        "definition": canvas_def,
                    },
                }
                prop_resp = client.post(
                    chat_url,
                    headers=admin_headers,
                    json={"question": "按 品牌 统计 价格 平均值", "proposal": base},
                )
                assert prop_resp.status_code == 200, prop_resp.text
                assert "data-analysis-proposal" in prop_resp.text, prop_resp.text

                # 3. 追加第 2 批数据（input_version 1 -> 2），旧提案立即失效标记 stale=True 拒绝静默应用。
                batch2_csv = "品牌,价格\n品牌丙,300\n"
                appended = client.post(
                    f"{ANALYSIS}/datasets/{ds_id}/batches",
                    headers=admin_headers,
                    json={
                        "expected_version": ds_info["version"],
                        "original_filename": "batch2.csv",
                        "batch_label": "第二批",
                        "xlsx": _b64(batch2_csv),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": [
                            {"index": 1, "name": "品牌", "kind": "dimension"},
                            {"index": 2, "name": "价格", "kind": "measure"},
                        ],
                    },
                )
                assert appended.status_code == 200, appended.text
                assert appended.json()["input_version"] == 2

                stale_review = client.post(review_url, headers=admin_headers, json={"action": "inspect", "base": base})
                assert stale_review.status_code == 200, stale_review.text
                assert stale_review.json()["state"] == "conflict"
                assert stale_review.json()["stale"] is True
                assert stale_review.json()["candidate"] is None

                # 4. 耗尽租户本月平台 AI Token 配额：拒绝新增调用（403 PLAN_LIMIT_EXCEEDED），保留画布/草稿/审计。
                with t_engine.connect() as conn:
                    audit_before = conn.execute(select(sa.func.count(TenantAuditEvent.id))).scalar_one()
                    canvases_before = conn.execute(select(sa.func.count(AnalysisCanvas.id))).scalar_one()
                    drafts_before = conn.execute(select(sa.func.count()).select_from(AnalysisDraft)).scalar_one()
                assert audit_before > 0
                assert canvases_before == 1
                assert drafts_before == 1

                p_engine = create_engine(url, poolclass=NullPool)
                with p_engine.begin() as conn:
                    month_start = shanghai_month_start(datetime.now(UTC))
                    updated = conn.execute(
                        sa.update(AiQuotaMonth)
                        .where(AiQuotaMonth.tenant_id == tenant.tenant_id, AiQuotaMonth.month == month_start)
                        .values(used_tokens=999_999_999)
                    )
                    assert updated.rowcount == 1

                calls_before = model_calls
                quota_resp = client.post(chat_url, headers=admin_headers, json={"question": "有哪些可用字段"})
                assert quota_resp.status_code == 403, quota_resp.text
                assert quota_resp.json()["code"] == "PLAN_LIMIT_EXCEEDED"
                assert model_calls == calls_before

                # 验证已有画布、草稿与审计记录完好无损。
                with t_engine.connect() as conn:
                    assert conn.execute(select(sa.func.count(AnalysisCanvas.id))).scalar_one() == canvases_before
                    drafts_after = conn.execute(select(sa.func.count()).select_from(AnalysisDraft)).scalar_one()
                    assert drafts_after == drafts_before
                    assert conn.execute(select(sa.func.count(TenantAuditEvent.id))).scalar_one() >= audit_before
        finally:
            asyncio.run(cleanup_golden_sample(sample))
