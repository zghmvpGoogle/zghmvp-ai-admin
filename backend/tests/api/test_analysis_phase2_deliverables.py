"""第二阶段专业成果交付后端测试：扩展可复核导出、多画布仪表盘、动态报告与不可变静态快照（P2-04 / #339）。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import secrets
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from uuid import UUID, uuid4

import polars as pl
import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.auth.authorization import SupportGrantSpec, TenantContext, load_tenant_grants
from app.auth.field_policy import FieldPolicyLevel
from app.auth.permissions import (
    ANALYSIS_CANVAS_EXECUTE,
    ANALYSIS_CANVAS_MANAGE,
    ANALYSIS_CANVAS_READ,
    ANALYSIS_DATASET_MANAGE,
    ANALYSIS_DATASET_READ,
    ORG_DEPARTMENT_READ,
    USER_EMPLOYEE_READ,
)
from app.auth.tenant_audit import TenantAuditAction
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import SecretBox, generate_encryption_key
from app.db.platform.plans import Plan as PlatformPlan
from app.db.platform.tenants import Tenant
from app.db.tenant.analysis import (
    AnalysisCanvasVersion,
    AnalysisReportMode,
    AnalysisRuleKind,
    AnalysisRuleSet,
    AnalysisRuleVersion,
)
from app.db.tenant.audit import TenantAuditEvent
from app.main import create_app
from app.modules.analysis import dashboards_service, export_formats, reports_service
from app.modules.analysis import phase2_deliverables_schemas as dto
from tests.api.test_analysis_chat import ANALYSIS
from tests.api.test_analysis_projects_and_policies_api import _grant_tenant_role
from tests.api.test_data_sources import _auth, _login_tenant, _make_settings
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import build_golden_sample, cleanup_golden_sample


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def _fixed_clock(moment: datetime) -> Callable[[], datetime]:
    return lambda: moment


async def _run_service_as[T](
    platform_url: str,
    tenant_db_url: str,
    *,
    tenant_id: UUID,
    tenant_code: str,
    tenant_name: str,
    account_id: UUID,
    employee_id: UUID,
    fn: Callable[[TenantContext, AsyncSession, AsyncSession], Awaitable[T]],
    support_session: bool = False,
) -> T:
    """打开独立的平台与租户异步会话并构造实时 TenantContext 执行服务函数（无事件循环连接池串用）。"""
    p_engine = create_async_engine(platform_url, poolclass=NullPool)
    t_engine = create_async_engine(tenant_db_url, poolclass=NullPool)
    try:
        p_sf = async_sessionmaker(p_engine, expire_on_commit=False)
        t_sf = async_sessionmaker(t_engine, expire_on_commit=False)
        async with p_sf() as p_sess, t_sf() as t_sess:
            plan_perms_raw = await p_sess.scalar(
                sa.select(PlatformPlan.permission_codes)
                .join(Tenant, Tenant.plan_id == PlatformPlan.id)
                .where(Tenant.id == tenant_id)
            )
            plan_perms = frozenset(plan_perms_raw or ())
            grants = await load_tenant_grants(
                t_sess,
                tenant_id=tenant_id,
                employee_id=employee_id,
                plan_permissions=plan_perms,
                platform_session=p_sess,
            )
            await p_sess.rollback()
            await t_sess.rollback()

            support_spec: SupportGrantSpec | None = None
            if support_session:
                support_spec = SupportGrantSpec(
                    grant_id=uuid4(),
                    grantor_employee_id=employee_id,
                    platform_admin_account_id=account_id,
                    permission_codes=frozenset({ANALYSIS_CANVAS_READ, ANALYSIS_DATASET_READ}),
                    department_ids=frozenset(),
                    max_field_level=FieldPolicyLevel.MASK,
                    expires_at=datetime(2099, 1, 1, tzinfo=UTC),
                )

            ctx = TenantContext(
                tenant_id=tenant_id,
                tenant_code=tenant_code,
                tenant_name=tenant_name,
                account_id=account_id,
                employee_id=employee_id,
                session_id=None,
                session_version=1,
                plan_permissions=plan_perms,
                request_id=f"req-{uuid4().hex[:8]}",
                grants=grants,
                support_grant_id=support_spec.grant_id if support_spec else None,
                support_spec=support_spec,
            )
            return await fn(ctx, t_sess, p_sess)
    finally:
        await t_engine.dispose()
        await p_engine.dispose()


def _create_file_dataset_via_api(
    client: TestClient,
    headers: dict[str, str],
    *,
    name: str,
    csv_text: str,
    project_id: str | None = None,
    policies: list[dict[str, object]] | None = None,
) -> tuple[str, int]:
    body: dict[str, object] = {
        "name": name,
        "original_filename": f"{name}.csv",
        "batch_label": "批次 1",
        "xlsx": _b64(csv_text),
        "sheet": "CSV",
        "file_format": "csv",
        "selected_columns": [
            {"index": 1, "name": "city", "kind": "dimension"},
            {"index": 2, "name": "store", "kind": "dimension"},
            {"index": 3, "name": "price", "kind": "measure"},
        ],
    }
    if project_id is not None:
        body["project_id"] = project_id
    if policies is not None:
        body["policies"] = policies
    resp = client.post(f"{ANALYSIS}/datasets/file", headers=headers, json=body)
    assert resp.status_code == 200, resp.text
    data = resp.json()
    return str(data["id"]), int(data["version"])


# ---------------------------------------------------------------------------
# 1. 扩展可复核导出渲染器（JSON / Parquet / HTML XSS 防护 / Markdown / Canvas JSON）
# ---------------------------------------------------------------------------


def test_extended_export_formats_json_parquet_html_xss_markdown_and_canvas_json() -> None:
    """验证扩展可复核导出渲染器五种格式、MIME 映射、小样本抑制占位、XSS 转义与 canvas_json 零业务行红线。"""
    assert (
        export_formats.media_type_for_export_format("xlsx")
        == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    assert export_formats.media_type_for_export_format("csv") == "text/csv; charset=utf-8"
    assert export_formats.media_type_for_export_format("json") == "application/json; charset=utf-8"
    assert export_formats.media_type_for_export_format("parquet") == "application/vnd.apache.parquet"
    assert export_formats.media_type_for_export_format("canvas_json") == "application/json; charset=utf-8"
    assert export_formats.media_type_for_export_format("html") == "text/html; charset=utf-8"
    assert export_formats.media_type_for_export_format("md") == "text/markdown; charset=utf-8"

    with pytest.raises(AppError) as unknown_exc:
        export_formats.media_type_for_export_format("exe")
    assert unknown_exc.value.code is ErrorCode.VALIDATION_FAILED

    export_id = uuid4()
    canvas_id = uuid4()
    dataset_id = uuid4()
    exported_at = datetime(2026, 12, 15, 10, 30, 0, tzinfo=UTC)
    watermark = '导出人：赵磊<script>alert("wm")</script> 租户：测试租户'

    secret_business_value = "绝密门店报价_998877"
    xss_cell = '<script>alert("xss")</script><img src=x onerror="alert(2)"> | 管道\n换行'
    frame = pl.DataFrame(
        {
            "city": ["华东一城", secret_business_value],
            "note": [xss_cell, "正常备注"],
            "price": [123.45, float("nan")],
            "count_n": [10, 20],
        }
    )
    plan_snapshot = {
        "schema_version": 2,
        "nodes": [
            {"id": "src", "type": "dataset", "config_version": 1, "config": {"dataset_id": str(dataset_id)}},
            {
                "id": "agg",
                "type": "aggregate",
                "config_version": 1,
                "config": {"groups": ["city"], "measures": [{"op": "sum", "column": "price", "alias": "price"}]},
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
        "positions": {},
    }
    evidence_payload = {
        "run_id": str(uuid4()),
        "canvas_id": str(canvas_id),
        "canvas_name": '市场报价<img src=x onerror=alert("title")>',
        "canvas_version": 3,
        "project_id": None,
        "node_id": "agg",
        "port": "output",
        "node_type": "aggregate",
        "is_recipe": True,
        "export_format": "json",
        "row_count": 2,
        "result_sha256": "a" * 64,
        "plan_sha256": "b" * 64,
        "plan_snapshot": plan_snapshot,
        "parameters_declared": [{"name": "target_city", "kind": "dimension"}],
        "parameters": {"target_city": "华东一城"},
        "rule_versions": {
            "auth_policy_revision": 7,
            "platform_config_version": 2,
            "tenant_config_version": 4,
            "min_group_size": 5,
        },
        "metric_definition": {
            "columns": {"city": "String", "note": "String", "price": "Float64", "count_n": "Int64"},
            "dimensions": ["city", "note"],
            "measures": ["price", "count_n"],
            "suppressed": False,
            "metric_summary": {"price": {"count": 1, "sum": "123.45", "min": "123.45", "max": "123.45"}},
        },
        "sources": [
            {
                "dataset_id": str(dataset_id),
                "name": "市场报价集",
                "kind": "file",
                "version": 2,
                "input_version": 3,
                "row_scope_mode": "all_rows",
                "row_scope_signature": "c" * 64,
                "required_operations": ["export", "run"],
                "field_levels": {"city": "plain", "price": "plain"},
            }
        ],
    }

    # 1) JSON 正常与小样本抑制
    json_bytes, json_mime = export_formats.render_extended_export(
        "json",
        frame=frame,
        suppressed=False,
        watermark_text=watermark,
        export_id=export_id,
        evidence_payload=evidence_payload,
        exported_at=exported_at,
    )
    assert json_mime == "application/json; charset=utf-8"
    parsed_json = json.loads(json_bytes.decode("utf-8"))
    assert parsed_json["row_count"] == 2
    assert parsed_json["suppressed"] is False
    assert parsed_json["evidence"]["canvas_version"] == 3
    assert parsed_json["evidence"]["result_sha256"] == "a" * 64
    assert parsed_json["rows"][0]["price"] == pytest.approx(123.45)
    assert parsed_json["rows"][1]["price"] is None  # NaN 转 null

    sup_json_bytes, _ = export_formats.render_extended_export(
        "json",
        frame=frame,
        suppressed=True,
        watermark_text=watermark,
        export_id=export_id,
        evidence_payload=evidence_payload,
        exported_at=exported_at,
    )
    sup_json_text = sup_json_bytes.decode("utf-8")
    assert secret_business_value not in sup_json_text
    assert "123.45" not in sup_json_text
    sup_json = json.loads(sup_json_text)
    assert sup_json["suppressed"] is True
    assert sup_json["row_count"] == 0
    assert sup_json["protected_display"] == "—"
    assert sup_json["rows"] == [{"city": "—", "note": "—", "price": "—", "count_n": "—"}]

    # 2) Parquet 正常与小样本抑制
    pq_bytes, pq_mime = export_formats.render_extended_export(
        "parquet",
        frame=frame,
        suppressed=False,
        watermark_text=watermark,
        export_id=export_id,
        evidence_payload=evidence_payload,
        exported_at=exported_at,
    )
    assert pq_mime == "application/vnd.apache.parquet"
    read_back = pl.read_parquet(io.BytesIO(pq_bytes))
    assert read_back.height == 2
    assert read_back.columns == ["city", "note", "price", "count_n"]
    assert read_back["count_n"].to_list() == [10, 20]

    sup_pq_bytes, _ = export_formats.render_extended_export(
        "parquet",
        frame=frame,
        suppressed=True,
        watermark_text=watermark,
        export_id=export_id,
        evidence_payload=evidence_payload,
        exported_at=exported_at,
    )
    sup_read = pl.read_parquet(io.BytesIO(sup_pq_bytes))
    assert sup_read.height == 1
    assert sup_read.columns == ["city", "note", "price", "count_n"]
    assert sup_read["city"].to_list() == ["—"]
    assert sup_read["note"].to_list() == ["—"]
    assert sup_read["price"].to_list() == [None]
    assert sup_read["count_n"].to_list() == [None]

    # 3) canvas_json 绝不含业务数据行，缺失 plan_snapshot 必报 422
    cj_bytes, cj_mime = export_formats.render_extended_export(
        "canvas_json",
        frame=frame,
        suppressed=False,
        watermark_text=watermark,
        export_id=export_id,
        evidence_payload=evidence_payload,
        exported_at=exported_at,
        plan_snapshot=plan_snapshot,
    )
    assert cj_mime == "application/json; charset=utf-8"
    cj_text = cj_bytes.decode("utf-8")
    assert secret_business_value not in cj_text
    assert "123.45" not in cj_text
    cj_doc = json.loads(cj_text)
    assert cj_doc["contains_business_rows"] is False
    assert "rows" not in cj_doc
    assert cj_doc["definition"]["schema_version"] == 2
    assert cj_doc["parameters_declared"] == [{"kind": "dimension", "name": "target_city"}]
    assert cj_doc["rule_versions"]["min_group_size"] == 5

    ev_without_plan = {k: v for k, v in evidence_payload.items() if k != "plan_snapshot"}
    with pytest.raises(AppError) as no_plan_exc:
        export_formats.render_extended_export(
            "canvas_json",
            frame=frame,
            suppressed=False,
            watermark_text=watermark,
            export_id=export_id,
            evidence_payload=ev_without_plan,
            exported_at=exported_at,
            plan_snapshot=None,
        )
    assert no_plan_exc.value.code is ErrorCode.VALIDATION_FAILED

    # 4) HTML 严格 XSS 转义、含水印与复核依据表
    html_bytes, html_mime = export_formats.render_extended_export(
        "html",
        frame=frame,
        suppressed=False,
        watermark_text=watermark,
        export_id=export_id,
        evidence_payload=evidence_payload,
        exported_at=exported_at,
    )
    assert html_mime == "text/html; charset=utf-8"
    html_text = html_bytes.decode("utf-8")
    assert "<!DOCTYPE html>" in html_text
    assert "<script>" not in html_text
    assert "<img " not in html_text
    assert "&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;" in html_text
    assert "&lt;img src=x onerror=&quot;alert(2)&quot;&gt;" in html_text
    assert "复核依据" in html_text
    assert "a" * 64 in html_text

    # 5) Markdown 报告含水印、指标摘要表、表格转义与复核依据节
    md_bytes, md_mime = export_formats.render_extended_export(
        "md",
        frame=frame,
        suppressed=False,
        watermark_text=watermark,
        export_id=export_id,
        evidence_payload=evidence_payload,
        exported_at=exported_at,
    )
    assert md_mime == "text/markdown; charset=utf-8"
    md_text = md_bytes.decode("utf-8")
    assert "> 水印：" in md_text
    assert "<script>" not in md_text
    assert "&lt;script&gt;" in md_text
    assert "\\| 管道 换行" in md_text
    assert "## 核心指标摘要" in md_text
    assert "## 复核依据" in md_text


# ---------------------------------------------------------------------------
# 2. 独立与项目内多画布仪表盘：权限边界、全局筛选、组件联动与无权组件防泄露
# ---------------------------------------------------------------------------


def test_multi_canvas_dashboard_crud_permissions_global_filters_linkage_and_denied_isolation(
    platform_admin_url: str,
) -> None:
    """真实 PG18 验证多画布仪表盘 CRUD、项目/独立权限隔离、全局筛选、组件联动及部分无权/涉人未保护组件不泄露。"""
    with temporary_platform_database(platform_admin_url) as (_, url):
        sample = asyncio.run(build_golden_sample(url))
        tenant_a = sample.tenants["A"]
        tenant_a_db_url = make_url(url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
        settings = _make_settings(url, secrets.token_hex(32), generate_encryption_key())
        box = SecretBox(settings.config_encryption_key.get_secret_value())
        clock = _fixed_clock(datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC))

        owner_acc = sample.accounts["赵磊"]
        owner_emp = owner_acc.employee_ids_by_tenant["A"]
        analyst_acc = sample.accounts["李华"]
        analyst_emp = analyst_acc.employee_ids_by_tenant["A"]
        outsider_acc = sample.accounts["王芳"]
        outsider_emp = outsider_acc.employee_ids_by_tenant["A"]

        for emp_id, perms in (
            (
                owner_emp,
                [
                    ANALYSIS_DATASET_READ,
                    ANALYSIS_DATASET_MANAGE,
                    ANALYSIS_CANVAS_READ,
                    ANALYSIS_CANVAS_MANAGE,
                    ANALYSIS_CANVAS_EXECUTE,
                    USER_EMPLOYEE_READ,
                    ORG_DEPARTMENT_READ,
                ],
            ),
            (
                analyst_emp,
                [
                    ANALYSIS_DATASET_READ,
                    ANALYSIS_CANVAS_READ,
                    ANALYSIS_CANVAS_EXECUTE,
                ],
            ),
            (
                outsider_emp,
                [
                    ANALYSIS_DATASET_READ,
                    ANALYSIS_CANVAS_READ,
                    ANALYSIS_CANVAS_EXECUTE,
                ],
            ),
        ):
            _grant_tenant_role(
                tenant_a_db_url,
                employee_id=emp_id,
                department_id=tenant_a.departments["sales_1"],
                permission_codes=perms,
            )

        app = create_app(settings=settings)
        try:
            with TestClient(app, base_url="https://testserver") as client:
                owner_headers = _auth(_login_tenant(client, username=owner_acc.username, tenant_id=tenant_a.tenant_id))

                # 创建项目 P1，赵磊为 owner，李华为 analyst，王芳为非成员
                proj_resp = client.post(
                    f"{ANALYSIS}/projects",
                    headers=owner_headers,
                    json={
                        "name": "二期多画布协作项目",
                        "members": [
                            {"grantee_type": "employee", "grantee_id": str(analyst_emp), "role": "analyst"},
                        ],
                    },
                )
                assert proj_resp.status_code == 200, proj_resp.text
                project_id = UUID(proj_resp.json()["id"])
                project_ver = int(proj_resp.json()["version"])

                # D1：公开业务表（赵磊与李华皆有 run 权限）
                d1_id, _ = _create_file_dataset_via_api(
                    client,
                    owner_headers,
                    name="华东华南市场表",
                    project_id=str(project_id),
                    csv_text="city,store,price\n华东一城,门店甲,100.0\n华东一城,门店乙,200.0\n华南一城,门店丙,50.0\n",
                    policies=[
                        {
                            "project_id": str(project_id),
                            "grantee_type": "employee",
                            "grantee_id": str(owner_emp),
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "allowed_operations": ["read", "run", "edit", "export", "code", "combine"],
                        },
                        {
                            "project_id": str(project_id),
                            "grantee_type": "employee",
                            "grantee_id": str(analyst_emp),
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "allowed_operations": ["read", "run"],
                        },
                    ],
                )

                # D2：机密成本表（仅赵磊有权，绝不授权李华）
                d2_id, _ = _create_file_dataset_via_api(
                    client,
                    owner_headers,
                    name="机密成本表",
                    project_id=str(project_id),
                    csv_text="city,store,price\n华东一城,机密仓,99999.0\n",
                    policies=[
                        {
                            "project_id": str(project_id),
                            "grantee_type": "employee",
                            "grantee_id": str(owner_emp),
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "allowed_operations": ["read", "run", "edit", "export"],
                        },
                    ],
                )

                # D3：涉人内部员工数据集（未聚合直接输出时必须被仪表盘拦截）
                d3_resp = client.post(
                    f"{ANALYSIS}/datasets",
                    headers=owner_headers,
                    json={
                        "name": "内部员工名册",
                        "project_id": str(project_id),
                        "definition": {"schema_version": 1, "kind": "employees"},
                    },
                )
                assert d3_resp.status_code == 200, d3_resp.text
                d3_id = str(d3_resp.json()["id"])
                d3_pol_resp = client.put(
                    f"{ANALYSIS}/datasets/{d3_id}/policies",
                    headers=owner_headers,
                    json={
                        "version": 1,
                        "policies": [
                            {
                                "project_id": str(project_id),
                                "grantee_type": "employee",
                                "grantee_id": str(owner_emp),
                                "effect": "allow",
                                "row_scope_mode": "department_domain",
                                "allowed_operations": ["read", "run"],
                            }
                        ],
                    },
                )
                assert d3_pol_resp.status_code == 200, d3_pol_resp.text

                # 画布 C1：带参数 target_city 的配方画布（全局筛选）+ 另一个直出聚合节点 agg_all（用于组件联动）
                c1_resp = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=owner_headers,
                    json={
                        "name": "市场价格分析画布",
                        "project_id": str(project_id),
                        "is_recipe": True,
                        "parameters": [{"name": "target_city", "kind": "dimension"}],
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {"id": "src", "type": "dataset", "config_version": 1, "config": {"dataset_id": d1_id}},
                                {
                                    "id": "flt",
                                    "type": "filter",
                                    "config_version": 1,
                                    "config": {"column": "city", "op": "eq", "parameter": "target_city"},
                                },
                                {
                                    "id": "agg_filtered",
                                    "type": "aggregate",
                                    "config_version": 1,
                                    "config": {
                                        "groups": ["city"],
                                        "measures": [
                                            {"op": "sum", "column": "price", "alias": "total_price"},
                                            {"op": "count", "alias": "cnt"},
                                        ],
                                    },
                                },
                                {
                                    "id": "agg_all",
                                    "type": "aggregate",
                                    "config_version": 1,
                                    "config": {
                                        "groups": ["city"],
                                        "measures": [{"op": "sum", "column": "price", "alias": "total_price"}],
                                    },
                                },
                            ],
                            "edges": [
                                {
                                    "id": "e1",
                                    "source": "src",
                                    "source_port": "output",
                                    "target": "flt",
                                    "target_port": "main",
                                    "ordinal": 0,
                                },
                                {
                                    "id": "e2",
                                    "source": "flt",
                                    "source_port": "output",
                                    "target": "agg_filtered",
                                    "target_port": "main",
                                    "ordinal": 0,
                                },
                                {
                                    "id": "e3",
                                    "source": "src",
                                    "source_port": "output",
                                    "target": "agg_all",
                                    "target_port": "main",
                                    "ordinal": 0,
                                },
                            ],
                        },
                    },
                )
                assert c1_resp.status_code == 200, c1_resp.text
                c1_id = UUID(c1_resp.json()["id"])

                # 画布 C2：机密成本画布
                c2_resp = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=owner_headers,
                    json={
                        "name": "机密成本画布",
                        "project_id": str(project_id),
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {"id": "src2", "type": "dataset", "config_version": 1, "config": {"dataset_id": d2_id}},
                                {
                                    "id": "agg2",
                                    "type": "aggregate",
                                    "config_version": 1,
                                    "config": {
                                        "groups": ["city"],
                                        "measures": [{"op": "sum", "column": "price", "alias": "secret_cost"}],
                                    },
                                },
                            ],
                            "edges": [
                                {
                                    "id": "e21",
                                    "source": "src2",
                                    "source_port": "output",
                                    "target": "agg2",
                                    "target_port": "main",
                                    "ordinal": 0,
                                }
                            ],
                        },
                    },
                )
                assert c2_resp.status_code == 200, c2_resp.text
                c2_id = UUID(c2_resp.json()["id"])

                # 画布 C3：未保护涉人明细画布（仅读取 employees，未做保护汇总）
                c3_resp = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=owner_headers,
                    json={
                        "name": "涉人未保护明细画布",
                        "project_id": str(project_id),
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "emp_src",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": d3_id},
                                }
                            ],
                            "edges": [],
                        },
                    },
                )
                assert c3_resp.status_code == 200, c3_resp.text
                c3_id = UUID(c3_resp.json()["id"])

                # 1. 创建多画布项目仪表盘并验证 canvas_ids 去重提取与审计落盘
                dash_create = dto.DashboardCreate(
                    name="华东经营多画布仪表盘",
                    description="涵盖公开行情、机密成本与说明",
                    project_id=project_id,
                    layout=dto.DashboardLayout(
                        columns=12,
                        widgets=[
                            dto.DashboardWidget(
                                widget_id="w_public_filtered",
                                title="按城市筛选价格汇总",
                                widget_type="chart",
                                canvas_id=c1_id,
                                node_id="agg_filtered",
                                port="output",
                                linkage_keys=["city"],
                            ),
                            dto.DashboardWidget(
                                widget_id="w_public_all",
                                title="全城市联动总览",
                                widget_type="table",
                                canvas_id=c1_id,
                                node_id="agg_all",
                                port="output",
                                linkage_keys=["city"],
                            ),
                            dto.DashboardWidget(
                                widget_id="w_secret",
                                title="机密成本汇总",
                                widget_type="metric",
                                canvas_id=c2_id,
                                node_id="agg2",
                                port="output",
                                metric_column="secret_cost",
                            ),
                            dto.DashboardWidget(
                                widget_id="w_person_raw",
                                title="未保护涉人明细",
                                widget_type="table",
                                canvas_id=c3_id,
                                node_id="emp_src",
                                port="output",
                            ),
                            dto.DashboardWidget(
                                widget_id="w_note",
                                title="分析说明",
                                widget_type="text",
                                text_content="多画布实时按权限计算",
                            ),
                        ],
                    ),
                    global_filters=[
                        dto.DashboardGlobalFilter(
                            filter_id="flt_city",
                            label="目标城市",
                            kind="dimension",
                            default_value="华东一城",
                            bindings=[dto.DashboardFilterBinding(canvas_id=c1_id, parameter_name="target_city")],
                        )
                    ],
                )
                created = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: dashboards_service.create_dashboard(
                            ctx, db, p, payload=dash_create, clock=clock
                        ),
                    )
                )
                assert created.version == 1
                dash_id = created.id

                detail = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: dashboards_service.get_dashboard(ctx, db, p, dashboard_id=dash_id),
                    )
                )
                assert detail.canvas_ids == [c1_id, c2_id, c3_id]  # 去重保序（C1 被两个组件引用但只记一次）
                assert detail.can_edit is True

                # 乐观锁更新测试（先传错版本 409，再传正确版本成功）
                with pytest.raises(AppError) as conflict_exc:
                    asyncio.run(
                        _run_service_as(
                            url,
                            tenant_a_db_url,
                            tenant_id=tenant_a.tenant_id,
                            tenant_code=tenant_a.code,
                            tenant_name=tenant_a.name,
                            account_id=owner_acc.account_id,
                            employee_id=owner_emp,
                            fn=lambda ctx, db, p: dashboards_service.update_dashboard(
                                ctx,
                                db,
                                p,
                                dashboard_id=dash_id,
                                payload=dto.DashboardUpdate(version=99, name="冲突名称"),
                                clock=clock,
                            ),
                        )
                    )
                assert conflict_exc.value.code is ErrorCode.OBJECT_VERSION_CONFLICT

                updated = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: dashboards_service.update_dashboard(
                            ctx,
                            db,
                            p,
                            dashboard_id=dash_id,
                            payload=dto.DashboardUpdate(version=1, name="华东经营多画布仪表盘 v2"),
                            clock=clock,
                        ),
                    )
                )
                assert updated.version == 2

                # 2. 非项目成员王芳返回 404，排障会话返回 403
                with pytest.raises(AppError) as outsider_exc:
                    asyncio.run(
                        _run_service_as(
                            url,
                            tenant_a_db_url,
                            tenant_id=tenant_a.tenant_id,
                            tenant_code=tenant_a.code,
                            tenant_name=tenant_a.name,
                            account_id=outsider_acc.account_id,
                            employee_id=outsider_emp,
                            fn=lambda ctx, db, p: dashboards_service.get_dashboard(ctx, db, p, dashboard_id=dash_id),
                        )
                    )
                assert outsider_exc.value.code is ErrorCode.NOT_FOUND

                with pytest.raises(AppError) as support_exc:
                    asyncio.run(
                        _run_service_as(
                            url,
                            tenant_a_db_url,
                            tenant_id=tenant_a.tenant_id,
                            tenant_code=tenant_a.code,
                            tenant_name=tenant_a.name,
                            account_id=owner_acc.account_id,
                            employee_id=owner_emp,
                            support_session=True,
                            fn=lambda ctx, db, p: dashboards_service.query_dashboard_data(
                                ctx,
                                db,
                                p,
                                dashboard_id=dash_id,
                                filter_values={},
                                box=box,
                                settings=settings,
                                clock=clock,
                            ),
                        )
                    )
                assert support_exc.value.code is ErrorCode.PERMISSION_DENIED

                # 3. 赵磊（全权）查询：全局筛选生效、组件联动生效、未保护涉人明细被安全拦截为 denied
                owner_data = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: dashboards_service.query_dashboard_data(
                            ctx,
                            db,
                            p,
                            dashboard_id=dash_id,
                            filter_values={"flt_city": "华东一城"},
                            linkage_filters={"city": "华南一城"},
                            source_widget_id="w_public_filtered",
                            box=box,
                            settings=settings,
                            clock=clock,
                        ),
                    )
                )
                by_wid = {w.widget_id: w for w in owner_data.widgets}
                assert by_wid["w_public_filtered"].status == "ok"
                assert by_wid["w_public_filtered"].canvas_id == c1_id
                assert by_wid["w_public_filtered"].node_id == "agg_filtered"
                assert by_wid["w_public_filtered"].port == "output"
                assert by_wid["w_public_filtered"].linkage_keys == ["city"]
                assert by_wid["w_public_filtered"].rows == [{"city": "华东一城", "total_price": 300.0, "cnt": 2}]

                # w_public_all 受 linkage_filters={"city": "华南一城"} 联动过滤（源组件为 w_public_filtered）
                assert by_wid["w_public_all"].status == "ok"
                assert by_wid["w_public_all"].rows == [{"city": "华南一城", "total_price": 50.0}]

                # w_secret 赵磊有权访问
                assert by_wid["w_secret"].status == "ok"
                assert by_wid["w_secret"].rows == [{"city": "华东一城", "secret_cost": 99999.0}]

                # w_person_raw 未保护涉人明细必须返回 denied 且零数据泄露
                assert by_wid["w_person_raw"].status == "denied"
                assert by_wid["w_person_raw"].rows == []
                assert by_wid["w_person_raw"].row_count == 0
                assert by_wid["w_person_raw"].columns == {}
                assert by_wid["w_person_raw"].canvas_version is None

                assert by_wid["w_note"].status == "ok"
                assert by_wid["w_note"].text_content == "多画布实时按权限计算"

                # 4. 李华（仅对 D1 有权、对 D2 无权）查询：公开组件正常返回，机密组件 denied 且零泄露
                analyst_data = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=analyst_acc.account_id,
                        employee_id=analyst_emp,
                        fn=lambda ctx, db, p: dashboards_service.query_dashboard_data(
                            ctx,
                            db,
                            p,
                            dashboard_id=dash_id,
                            filter_values={"flt_city": "华南一城"},
                            box=box,
                            settings=settings,
                            clock=clock,
                        ),
                    )
                )
                a_by_wid = {w.widget_id: w for w in analyst_data.widgets}
                assert a_by_wid["w_public_filtered"].status == "ok"
                assert a_by_wid["w_public_filtered"].rows == [{"city": "华南一城", "total_price": 50.0, "cnt": 1}]
                assert a_by_wid["w_public_all"].status == "ok"
                assert a_by_wid["w_public_all"].row_count == 2

                secret_w = a_by_wid["w_secret"]
                assert secret_w.status == "denied"
                assert secret_w.rows == []
                assert secret_w.row_count == 0
                assert secret_w.columns == {}
                assert secret_w.canvas_version is None
                assert secret_w.metric_summary == {}
                assert "99999" not in json.dumps(secret_w.model_dump(mode="json"), ensure_ascii=False)
                assert "secret_cost" not in json.dumps(secret_w.model_dump(mode="json"), ensure_ascii=False)

                # 5. 将李华项目角色降为 viewer 后，仪表盘可读但数据组件不再绕过 can_run（全部 denied）
                demote = client.put(
                    f"{ANALYSIS}/projects/{project_id}/members",
                    headers=owner_headers,
                    json={
                        "version": project_ver,
                        "members": [{"grantee_type": "employee", "grantee_id": str(analyst_emp), "role": "viewer"}],
                    },
                )
                assert demote.status_code == 200, demote.text
                project_ver = int(demote.json()["version"])

                viewer_data = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=analyst_acc.account_id,
                        employee_id=analyst_emp,
                        fn=lambda ctx, db, p: dashboards_service.query_dashboard_data(
                            ctx,
                            db,
                            p,
                            dashboard_id=dash_id,
                            filter_values={"flt_city": "华东一城"},
                            box=box,
                            settings=settings,
                            clock=clock,
                        ),
                    )
                )
                v_by_wid = {w.widget_id: w for w in viewer_data.widgets}
                assert v_by_wid["w_public_filtered"].status == "denied"
                assert v_by_wid["w_public_filtered"].rows == []

                # 6. 归档项目后，项目内仪表盘仍可读，但编辑与删除被 403 拒绝
                archive = client.patch(
                    f"{ANALYSIS}/projects/{project_id}",
                    headers=owner_headers,
                    json={"version": project_ver, "status": "archived"},
                )
                assert archive.status_code == 200, archive.text
                with pytest.raises(AppError) as archived_exc:
                    asyncio.run(
                        _run_service_as(
                            url,
                            tenant_a_db_url,
                            tenant_id=tenant_a.tenant_id,
                            tenant_code=tenant_a.code,
                            tenant_name=tenant_a.name,
                            account_id=owner_acc.account_id,
                            employee_id=owner_emp,
                            fn=lambda ctx, db, p: dashboards_service.update_dashboard(
                                ctx,
                                db,
                                p,
                                dashboard_id=dash_id,
                                payload=dto.DashboardUpdate(version=2, name="归档后尝试修改"),
                                clock=clock,
                            ),
                        )
                    )
                assert archived_exc.value.code is ErrorCode.PERMISSION_DENIED

                # 7. 独立仪表盘：仅创建者或 ANALYSIS_CANVAS_MANAGE 可读写，普通只读用户王芳 404
                standalone_created = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: dashboards_service.create_dashboard(
                            ctx,
                            db,
                            p,
                            payload=dto.DashboardCreate(name="独立分析仪表盘"),
                            clock=clock,
                        ),
                    )
                )
                with pytest.raises(AppError) as standalone_outsider_exc:
                    asyncio.run(
                        _run_service_as(
                            url,
                            tenant_a_db_url,
                            tenant_id=tenant_a.tenant_id,
                            tenant_code=tenant_a.code,
                            tenant_name=tenant_a.name,
                            account_id=outsider_acc.account_id,
                            employee_id=outsider_emp,
                            fn=lambda ctx, db, p: dashboards_service.get_dashboard(
                                ctx, db, p, dashboard_id=standalone_created.id
                            ),
                        )
                    )
                assert standalone_outsider_exc.value.code is ErrorCode.NOT_FOUND

                deleted = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: dashboards_service.delete_dashboard(
                            ctx, db, p, dashboard_id=standalone_created.id, version=1, clock=clock
                        ),
                    )
                )
                assert deleted.id == standalone_created.id

                # 核对审计日志
                eng = create_engine(tenant_a_db_url, poolclass=NullPool)
                try:
                    with eng.connect() as conn:
                        ops = list(
                            conn.execute(
                                sa.select(TenantAuditEvent.detail["operation"].astext).where(
                                    TenantAuditEvent.action == TenantAuditAction.ANALYSIS_DASHBOARD_WRITE.value
                                )
                            ).scalars()
                        )
                        assert {"create", "update", "delete"} <= set(ops)
                finally:
                    eng.dispose()
        finally:
            asyncio.run(cleanup_golden_sample(sample))


# ---------------------------------------------------------------------------
# 3. 动态报告随新批次数据刷新 + 静态报告零漂移 + 禁临时 Excel / 未保护涉人明细 + 撤权即 403
# ---------------------------------------------------------------------------


def test_dynamic_report_refresh_static_snapshot_zero_drift_temp_excel_block_and_revocation(
    platform_admin_url: str,
) -> None:
    """真实 PG18 端到端验收：
    1. 动态报告随新批次数据追加与画布更新实时刷新，无权块返回 denied 不泄露数值；
    2. 禁止含临时 ExcelNode（422 temp_excel_not_publishable）或未保护涉人明细（403）的画布发布为静态报告；
    3. 静态快照发布后，源数据集追加批次、规则集升级 v1->v2、画布与报告改版，静态快照数值与 snapshot_sha256 零漂移；
    4. 撤权即阻断：撤销 export / 撤销 code / 行级范围收窄 / 字段策略降权 / 移出项目 / 排障会话 -> 立即 403；
    5. 跨租户隔离：租户 B 不可访问租户 A 的报告与快照（404）。
    """
    with temporary_platform_database(platform_admin_url) as (_, url):
        sample = asyncio.run(build_golden_sample(url))
        tenant_a = sample.tenants["A"]
        tenant_b = sample.tenants["B"]
        tenant_a_db_url = make_url(url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
        tenant_b_db_url = make_url(url).set(database=tenant_b.database_name).render_as_string(hide_password=False)
        settings = _make_settings(url, secrets.token_hex(32), generate_encryption_key())
        box = SecretBox(settings.config_encryption_key.get_secret_value())
        clock = _fixed_clock(datetime(2026, 12, 15, 14, 0, 0, tzinfo=UTC))

        owner_acc = sample.accounts["赵磊"]
        owner_emp = owner_acc.employee_ids_by_tenant["A"]
        viewer_acc = sample.accounts["李华"]
        viewer_emp = viewer_acc.employee_ids_by_tenant["A"]
        tenant_b_acc = sample.accounts["陈静"]
        tenant_b_emp = tenant_b_acc.employee_ids_by_tenant["B"]

        _grant_tenant_role(
            tenant_a_db_url,
            employee_id=owner_emp,
            department_id=tenant_a.departments["sales_1"],
            permission_codes=[
                ANALYSIS_DATASET_READ,
                ANALYSIS_DATASET_MANAGE,
                ANALYSIS_CANVAS_READ,
                ANALYSIS_CANVAS_MANAGE,
                ANALYSIS_CANVAS_EXECUTE,
                USER_EMPLOYEE_READ,
                ORG_DEPARTMENT_READ,
            ],
        )
        _grant_tenant_role(
            tenant_a_db_url,
            employee_id=viewer_emp,
            department_id=tenant_a.departments["sales_1"],
            permission_codes=[
                ANALYSIS_DATASET_READ,
                ANALYSIS_CANVAS_READ,
                ANALYSIS_CANVAS_EXECUTE,
            ],
        )
        _grant_tenant_role(
            tenant_b_db_url,
            employee_id=tenant_b_emp,
            department_id=next(iter(tenant_b.departments.values())),
            permission_codes=[
                ANALYSIS_DATASET_READ,
                ANALYSIS_CANVAS_READ,
                ANALYSIS_CANVAS_MANAGE,
                ANALYSIS_CANVAS_EXECUTE,
            ],
        )

        app = create_app(settings=settings)
        try:
            with TestClient(app, base_url="https://testserver") as client:
                owner_headers = _auth(_login_tenant(client, username=owner_acc.username, tenant_id=tenant_a.tenant_id))

                # 创建项目 P1，李华先作为 analyst 参与
                proj_resp = client.post(
                    f"{ANALYSIS}/projects",
                    headers=owner_headers,
                    json={
                        "name": "价格季度报告项目",
                        "members": [
                            {"grantee_type": "employee", "grantee_id": str(viewer_emp), "role": "analyst"},
                        ],
                    },
                )
                assert proj_resp.status_code == 200, proj_resp.text
                project_id = UUID(proj_resp.json()["id"])
                project_ver = int(proj_resp.json()["version"])

                # 持久文件数据集：批次 1（华东一城 60 + 华南一城 40 = 100）
                ds_id, ds_ver = _create_file_dataset_via_api(
                    client,
                    owner_headers,
                    name="季度门店报价集",
                    project_id=str(project_id),
                    csv_text="city,store,price\n华东一城,门店A,60.0\n华南一城,门店B,40.0\n",
                    policies=[
                        {
                            "project_id": str(project_id),
                            "grantee_type": "employee",
                            "grantee_id": str(owner_emp),
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "allowed_operations": ["read", "run", "edit", "code", "combine", "export"],
                        },
                        {
                            "project_id": str(project_id),
                            "grantee_type": "employee",
                            "grantee_id": str(viewer_emp),
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "allowed_operations": ["read", "run", "code", "export"],
                        },
                    ],
                )
                # 同步读取最新数据集版本
                pol_list = client.get(f"{ANALYSIS}/datasets/{ds_id}/policies", headers=owner_headers)
                assert pol_list.status_code == 200, pol_list.text
                ds_ver = int(pol_list.json()["version"])

                # 涉人数据集（测试禁止发布未保护涉人明细）
                emp_ds_resp = client.post(
                    f"{ANALYSIS}/datasets",
                    headers=owner_headers,
                    json={
                        "name": "报告涉人名册",
                        "project_id": str(project_id),
                        "definition": {"schema_version": 1, "kind": "employees"},
                    },
                )
                assert emp_ds_resp.status_code == 200, emp_ds_resp.text
                emp_ds_id = str(emp_ds_resp.json()["id"])
                assert (
                    client.put(
                        f"{ANALYSIS}/datasets/{emp_ds_id}/policies",
                        headers=owner_headers,
                        json={
                            "version": 1,
                            "policies": [
                                {
                                    "project_id": str(project_id),
                                    "grantee_type": "employee",
                                    "grantee_id": str(owner_emp),
                                    "effect": "allow",
                                    "row_scope_mode": "department_domain",
                                    "allowed_operations": ["read", "run", "export"],
                                }
                            ],
                        },
                    ).status_code
                    == 200
                )

                # 画布 1：聚合汇总画布 C_agg
                c_agg_resp = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=owner_headers,
                    json={
                        "name": "季度均价汇总画布",
                        "project_id": str(project_id),
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {"id": "src", "type": "dataset", "config_version": 1, "config": {"dataset_id": ds_id}},
                                {
                                    "id": "agg",
                                    "type": "aggregate",
                                    "config_version": 1,
                                    "config": {
                                        "groups": ["city"],
                                        "measures": [
                                            {"op": "sum", "column": "price", "alias": "sum_price"},
                                            {"op": "count", "alias": "row_cnt"},
                                        ],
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
                assert c_agg_resp.status_code == 200, c_agg_resp.text
                c_agg_id = UUID(c_agg_resp.json()["id"])

                # 画布 2：含 SQL 节点的指标画布 C_sql（依赖 code 操作权限；受限 SQL 输出 metric_0/metric_1）
                sql_text = 'SELECT count(*), sum("price") FROM dataset'
                c_sql_resp = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=owner_headers,
                    json={
                        "name": "SQL 总览指标画布",
                        "project_id": str(project_id),
                        "sql_confirmations": {"sql_total": hashlib.sha256(sql_text.encode("utf-8")).hexdigest()},
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {"id": "src", "type": "dataset", "config_version": 1, "config": {"dataset_id": ds_id}},
                                {
                                    "id": "sql_total",
                                    "type": "sql",
                                    "config_version": 1,
                                    "config": {"sql": sql_text},
                                },
                            ],
                            "edges": [
                                {
                                    "id": "e1",
                                    "source": "src",
                                    "source_port": "output",
                                    "target": "sql_total",
                                    "target_port": "main",
                                    "ordinal": 0,
                                }
                            ],
                        },
                    },
                )
                assert c_sql_resp.status_code == 200, c_sql_resp.text
                c_sql_id = UUID(c_sql_resp.json()["id"])

                # 画布 3：含临时 ExcelNode 的画布 C_excel
                c_excel_resp = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=owner_headers,
                    json={
                        "name": "临时零落盘表格画布",
                        "project_id": str(project_id),
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "tmp_excel",
                                    "type": "excel",
                                    "config_version": 1,
                                    "config": {"columns": {"city": "dimension", "price": "measure"}},
                                }
                            ],
                            "edges": [],
                        },
                    },
                )
                assert c_excel_resp.status_code == 200, c_excel_resp.text
                c_excel_id = UUID(c_excel_resp.json()["id"])

                # 画布 4：未保护涉人明细画布 C_person
                c_person_resp = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=owner_headers,
                    json={
                        "name": "未保护涉人画布",
                        "project_id": str(project_id),
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "emp_raw",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": emp_ds_id},
                                }
                            ],
                            "edges": [],
                        },
                    },
                )
                assert c_person_resp.status_code == 200, c_person_resp.text
                c_person_id = UUID(c_person_resp.json()["id"])

                # 在租户库中登记规则集 v1 与 C_agg v1 的画布版本映射，以检验规则升级 v1->v2 时的静态零漂移
                rule_set_id = uuid4()
                rule_v1_sha = hashlib.sha256(b"rule-v1-mapping").hexdigest()
                rule_v2_sha = hashlib.sha256(b"rule-v2-mapping").hexdigest()
                eng = create_engine(tenant_a_db_url, poolclass=NullPool)
                try:
                    with eng.begin() as conn:
                        conn.execute(
                            sa.insert(AnalysisRuleSet).values(
                                id=rule_set_id,
                                project_id=project_id,
                                name="城市标准名映射规则",
                                rule_kind=AnalysisRuleKind.VALUE_MAPPING.value,
                                latest_version=1,
                                version=1,
                                owner_employee_id=owner_emp,
                            )
                        )
                        conn.execute(
                            sa.insert(AnalysisRuleVersion).values(
                                id=uuid4(),
                                rule_set_id=rule_set_id,
                                version_no=1,
                                change_note="初始规则 v1",
                                rules_json=[{"from": "沪", "to": "华东一城"}],
                                rules_sha256=rule_v1_sha,
                                published_by_employee_id=owner_emp,
                            )
                        )
                        conn.execute(
                            sa.insert(AnalysisCanvasVersion).values(
                                id=uuid4(),
                                canvas_id=c_agg_id,
                                version=1,
                                name="季度均价汇总画布",
                                definition={},
                                parameters=[],
                                is_recipe=False,
                                dataset_ids=[ds_id],
                                rule_versions={str(rule_set_id): 1},
                                plan_sha256="1" * 64,
                                created_by=owner_emp,
                            )
                        )
                finally:
                    eng.dispose()

                # 1. 创建动态/静态协作报告（故意在标题与文本块内嵌 XSS 载荷，验证导出 HTML 时严格转义）
                report_create = dto.ReportCreate(
                    title='季度市场价格报告<script>alert("rpt")</script>',
                    description="含文本、表格、指标与 AI 事实结论",
                    project_id=project_id,
                    mode=AnalysisReportMode.DYNAMIC,
                    blocks=[
                        dto.ReportBlock(
                            block_id="b_intro",
                            block_type="text",
                            title="背景说明",
                            content='本报告统计各城门店报价<img src=x onerror="alert(1)">',
                        ),
                        dto.ReportBlock(
                            block_id="b_table",
                            block_type="canvas_table",
                            title="各城市汇总表",
                            canvas_id=c_agg_id,
                            node_id="agg",
                            port="output",
                        ),
                        dto.ReportBlock(
                            block_id="b_metric",
                            block_type="canvas_metric",
                            title="总金额与行数指标",
                            canvas_id=c_sql_id,
                            node_id="sql_total",
                            port="output",
                            metric_column="metric_1",
                        ),
                        dto.ReportBlock(
                            block_id="b_ai",
                            block_type="ai_conclusion",
                            title="AI 事实结论",
                            content="批次 1 总报价为 100.0 元",
                            conclusion_category="fact",
                            evidence_note="基于持久文件集批次 1 与城市规则 v1",
                            canvas_id=c_agg_id,
                            node_id="agg",
                            port="output",
                        ),
                    ],
                )
                created_rpt = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: reports_service.create_report(
                            ctx, db, p, payload=report_create, clock=clock
                        ),
                    )
                )
                report_id = created_rpt.id
                assert created_rpt.version == 1

                # 动态报告在批次 1 渲染结果：grand_total = 100.0，input_version = 1
                dyn_b1 = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: reports_service.render_dynamic_report(
                            ctx,
                            db,
                            p,
                            report_id=report_id,
                            parameter_values={},
                            box=box,
                            settings=settings,
                            clock=clock,
                        ),
                    )
                )
                dyn_b1_map = {b.block_id: b for b in dyn_b1.blocks}
                assert dyn_b1_map["b_metric"].status == "ok"
                assert dyn_b1_map["b_metric"].rows[0]["metric_1"] == pytest.approx(100.0)
                assert dyn_b1_map["b_table"].source_versions[0]["input_version"] == 1
                assert dyn_b1_map["b_table"].trace_link == f"/analysis/canvases/{c_agg_id}?node=agg&port=output"

                # 2. 发布不可变静态报告快照 v1（先验证乐观锁冲突 409，再正常发布）
                with pytest.raises(AppError) as pub_conflict:
                    asyncio.run(
                        _run_service_as(
                            url,
                            tenant_a_db_url,
                            tenant_id=tenant_a.tenant_id,
                            tenant_code=tenant_a.code,
                            tenant_name=tenant_a.name,
                            account_id=owner_acc.account_id,
                            employee_id=owner_emp,
                            fn=lambda ctx, db, p: reports_service.publish_static_report(
                                ctx,
                                db,
                                p,
                                report_id=report_id,
                                payload=dto.ReportPublishRequest(version=9, publish_note="过期版本"),
                                box=box,
                                settings=settings,
                                clock=clock,
                            ),
                        )
                    )
                assert pub_conflict.value.code is ErrorCode.OBJECT_VERSION_CONFLICT

                snap_v1 = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: reports_service.publish_static_report(
                            ctx,
                            db,
                            p,
                            report_id=report_id,
                            payload=dto.ReportPublishRequest(version=1, publish_note="Q4 初版冻结"),
                            box=box,
                            settings=settings,
                            clock=clock,
                        ),
                    )
                )
                assert snap_v1.publish_version == 1
                assert len(snap_v1.snapshot_sha256) == 64
                snap_v1_sha = snap_v1.snapshot_sha256
                v1_blocks = {b.block_id: b for b in snap_v1.frozen_blocks}
                assert v1_blocks["b_metric"].rows[0]["metric_1"] == pytest.approx(100.0)
                assert snap_v1.evidence["rule_versions"]["business_rule_sets"][str(rule_set_id)]["version_no"] == 1
                assert snap_v1.evidence["rule_versions"]["business_rule_sets"][str(rule_set_id)]["rules_sha256"] == (
                    rule_v1_sha
                )
                sql_src_ev = next(s for s in snap_v1.evidence["sources"] if s["canvas_id"] == str(c_sql_id))
                assert "code" in sql_src_ev["required_operations"]
                assert "export" in sql_src_ev["required_operations"]

                # 3. 验证临时 Excel 画布（422 temp_excel_not_publishable）与未保护涉人画布（403）严禁发布静态报告
                rpt_excel = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: reports_service.create_report(
                            ctx,
                            db,
                            p,
                            payload=dto.ReportCreate(
                                title="含临时表格报告",
                                project_id=project_id,
                                blocks=[
                                    dto.ReportBlock(
                                        block_id="b_tmp",
                                        block_type="canvas_table",
                                        canvas_id=c_excel_id,
                                        node_id="tmp_excel",
                                    )
                                ],
                            ),
                            clock=clock,
                        ),
                    )
                )
                with pytest.raises(AppError) as excel_pub_exc:
                    asyncio.run(
                        _run_service_as(
                            url,
                            tenant_a_db_url,
                            tenant_id=tenant_a.tenant_id,
                            tenant_code=tenant_a.code,
                            tenant_name=tenant_a.name,
                            account_id=owner_acc.account_id,
                            employee_id=owner_emp,
                            fn=lambda ctx, db, p: reports_service.publish_static_report(
                                ctx,
                                db,
                                p,
                                report_id=rpt_excel.id,
                                payload=dto.ReportPublishRequest(version=1),
                                box=box,
                                settings=settings,
                                clock=clock,
                            ),
                        )
                    )
                assert excel_pub_exc.value.code is ErrorCode.VALIDATION_FAILED
                assert excel_pub_exc.value.detail is not None
                assert excel_pub_exc.value.detail["reason"] == "temp_excel_not_publishable"

                rpt_person = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: reports_service.create_report(
                            ctx,
                            db,
                            p,
                            payload=dto.ReportCreate(
                                title="含未保护涉人明细报告",
                                project_id=project_id,
                                blocks=[
                                    dto.ReportBlock(
                                        block_id="b_emp",
                                        block_type="canvas_table",
                                        canvas_id=c_person_id,
                                        node_id="emp_raw",
                                    )
                                ],
                            ),
                            clock=clock,
                        ),
                    )
                )
                with pytest.raises(AppError) as person_pub_exc:
                    asyncio.run(
                        _run_service_as(
                            url,
                            tenant_a_db_url,
                            tenant_id=tenant_a.tenant_id,
                            tenant_code=tenant_a.code,
                            tenant_name=tenant_a.name,
                            account_id=owner_acc.account_id,
                            employee_id=owner_emp,
                            fn=lambda ctx, db, p: reports_service.publish_static_report(
                                ctx,
                                db,
                                p,
                                report_id=rpt_person.id,
                                payload=dto.ReportPublishRequest(version=1),
                                box=box,
                                settings=settings,
                                clock=clock,
                            ),
                        )
                    )
                assert person_pub_exc.value.code is ErrorCode.PERMISSION_DENIED

                # 4. 变更上游三要素：追加数据批次 2 (+7777.25 -> 7877.25)、规则集升级 v1->v2、修改画布 C_agg v1->v2
                append_resp = client.post(
                    f"{ANALYSIS}/datasets/{ds_id}/batches",
                    headers=owner_headers,
                    json={
                        "expected_version": ds_ver,
                        "original_filename": "batch2.csv",
                        "batch_label": "批次 2",
                        "xlsx": _b64("city,store,price\n华东一城,门店C,7777.25\n"),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": [
                            {"index": 1, "name": "city", "kind": "dimension"},
                            {"index": 2, "name": "store", "kind": "dimension"},
                            {"index": 3, "name": "price", "kind": "measure"},
                        ],
                    },
                )
                assert append_resp.status_code == 200, append_resp.text
                ds_ver = int(append_resp.json()["version"])

                # 升级标准化规则 v1 -> v2
                eng = create_engine(tenant_a_db_url, poolclass=NullPool)
                try:
                    with eng.begin() as conn:
                        conn.execute(
                            sa.insert(AnalysisRuleVersion).values(
                                id=uuid4(),
                                rule_set_id=rule_set_id,
                                version_no=2,
                                change_note="规则升级 v2",
                                rules_json=[{"from": "沪", "to": "华东核心城"}],
                                rules_sha256=rule_v2_sha,
                                published_by_employee_id=owner_emp,
                            )
                        )
                        conn.execute(
                            sa.update(AnalysisRuleSet)
                            .where(AnalysisRuleSet.id == rule_set_id)
                            .values(latest_version=2, version=2)
                        )
                finally:
                    eng.dispose()

                # 修改画布 C_agg（版本 1 -> 2）
                upd_canvas = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=owner_headers,
                    json={
                        "id": str(c_agg_id),
                        "version": 1,
                        "project_id": str(project_id),
                        "name": "季度均价汇总画布_改版",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {"id": "src", "type": "dataset", "config_version": 1, "config": {"dataset_id": ds_id}},
                                {
                                    "id": "agg",
                                    "type": "aggregate",
                                    "config_version": 1,
                                    "config": {
                                        "groups": ["city"],
                                        "measures": [
                                            {"op": "sum", "column": "price", "alias": "sum_price"},
                                            {"op": "avg", "column": "price", "alias": "avg_price"},
                                        ],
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
                assert upd_canvas.status_code == 200, upd_canvas.text
                assert upd_canvas.json()["version"] == 2

                # 4a. 动态报告实时反映新批次 7877.25、input_version=2、canvas_version=2
                dyn_b2 = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: reports_service.render_dynamic_report(
                            ctx,
                            db,
                            p,
                            report_id=report_id,
                            parameter_values={},
                            box=box,
                            settings=settings,
                            clock=clock,
                        ),
                    )
                )
                dyn_b2_map = {b.block_id: b for b in dyn_b2.blocks}
                assert dyn_b2_map["b_metric"].rows[0]["metric_1"] == pytest.approx(7877.25)
                assert dyn_b2_map["b_table"].canvas_version == 2
                assert dyn_b2_map["b_table"].source_versions[0]["input_version"] == 2

                # 4b. 核心验收点 1（零漂移）：读取与导出静态快照 v1，数值、规则版本与 snapshot_sha256 原样不变！
                reread_v1 = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: reports_service.get_report_snapshot(
                            ctx, db, p, report_id=report_id, publish_version=1
                        ),
                    )
                )
                assert reread_v1.snapshot_sha256 == snap_v1_sha
                rr_blocks = {b.block_id: b for b in reread_v1.frozen_blocks}
                assert rr_blocks["b_metric"].rows[0]["metric_1"] == pytest.approx(100.0)
                assert rr_blocks["b_table"].canvas_version == 1
                assert rr_blocks["b_table"].source_versions[0]["input_version"] == 1
                assert reread_v1.evidence["rule_versions"]["business_rule_sets"][str(rule_set_id)]["version_no"] == 1

                # 静态快照导出 HTML / MD / JSON 均反映冻结 100.0 且 HTML 严防 XSS
                for exp_fmt in ("html", "md", "json"):
                    exp_resp = asyncio.run(
                        _run_service_as(
                            url,
                            tenant_a_db_url,
                            tenant_id=tenant_a.tenant_id,
                            tenant_code=tenant_a.code,
                            tenant_name=tenant_a.name,
                            account_id=owner_acc.account_id,
                            employee_id=owner_emp,
                            fn=lambda ctx, db, p, f=exp_fmt: reports_service.export_report_snapshot(
                                ctx, db, p, report_id=report_id, publish_version=1, export_format=f, clock=clock
                            ),
                        )
                    )
                    assert exp_resp.status_code == 200
                    assert exp_resp.headers["x-content-type-options"] == "nosniff"
                    body_text = bytes(exp_resp.body).decode("utf-8")
                    assert "100" in body_text
                    assert "7877.25" not in body_text
                    assert snap_v1_sha in body_text
                    if exp_fmt == "json":
                        exported_doc = json.loads(body_text)
                        exp_metric = next(b for b in exported_doc["frozen_blocks"] if b["block_id"] == "b_metric")
                        assert exp_metric["rows"][0]["metric_1"] == pytest.approx(100.0)
                    if exp_fmt == "html":
                        assert "<script>" not in body_text
                        assert "<img " not in body_text
                        assert "&lt;script&gt;alert(&quot;rpt&quot;)&lt;/script&gt;" in body_text

                # 5. 核心验收点 2（撤权即阻断）：对协作成员李华逐一验证 5 种撤权/降权/收窄场景
                # 5a. 李华当前权限完整（项目成员 + all_rows + run/code/export），读取与导出均成功
                lihua_snap = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=viewer_acc.account_id,
                        employee_id=viewer_emp,
                        fn=lambda ctx, db, p: reports_service.get_report_snapshot(
                            ctx, db, p, report_id=report_id, publish_version=1
                        ),
                    )
                )
                assert lihua_snap.snapshot_sha256 == snap_v1_sha

                lihua_exp_ok = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=viewer_acc.account_id,
                        employee_id=viewer_emp,
                        fn=lambda ctx, db, p: reports_service.export_report_snapshot(
                            ctx, db, p, report_id=report_id, publish_version=1, export_format="md", clock=clock
                        ),
                    )
                )
                assert lihua_exp_ok.status_code == 200

                def _replace_ds_policy_for_viewer(viewer_policy: dict[str, object] | None) -> None:
                    nonlocal ds_ver
                    policies: list[dict[str, object]] = [
                        {
                            "project_id": str(project_id),
                            "grantee_type": "employee",
                            "grantee_id": str(owner_emp),
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "allowed_operations": ["read", "run", "edit", "code", "combine", "export"],
                        }
                    ]
                    if viewer_policy is not None:
                        policies.append(viewer_policy)
                    resp = client.put(
                        f"{ANALYSIS}/datasets/{ds_id}/policies",
                        headers=owner_headers,
                        json={"version": ds_ver, "policies": policies},
                    )
                    assert resp.status_code == 200, resp.text
                    ds_ver += 1

                # 5b. 撤销 export 操作（保留 read/run/code）：读快照仍可，导出快照立即 403！
                _replace_ds_policy_for_viewer(
                    {
                        "project_id": str(project_id),
                        "grantee_type": "employee",
                        "grantee_id": str(viewer_emp),
                        "effect": "allow",
                        "row_scope_mode": "all_rows",
                        "allowed_operations": ["read", "run", "code"],
                    }
                )
                assert (
                    asyncio.run(
                        _run_service_as(
                            url,
                            tenant_a_db_url,
                            tenant_id=tenant_a.tenant_id,
                            tenant_code=tenant_a.code,
                            tenant_name=tenant_a.name,
                            account_id=viewer_acc.account_id,
                            employee_id=viewer_emp,
                            fn=lambda ctx, db, p: reports_service.get_report_snapshot(
                                ctx, db, p, report_id=report_id, publish_version=1
                            ),
                        )
                    ).snapshot_sha256
                    == snap_v1_sha
                )
                with pytest.raises(AppError) as no_export_exc:
                    asyncio.run(
                        _run_service_as(
                            url,
                            tenant_a_db_url,
                            tenant_id=tenant_a.tenant_id,
                            tenant_code=tenant_a.code,
                            tenant_name=tenant_a.name,
                            account_id=viewer_acc.account_id,
                            employee_id=viewer_emp,
                            fn=lambda ctx, db, p: reports_service.export_report_snapshot(
                                ctx, db, p, report_id=report_id, publish_version=1, export_format="html", clock=clock
                            ),
                        )
                    )
                assert no_export_exc.value.code is ErrorCode.PERMISSION_DENIED

                # 5c. 撤销 code 操作（保留 read/run/export）：动态报告中 SQL 块变 denied，静态快照读/导均 403！
                _replace_ds_policy_for_viewer(
                    {
                        "project_id": str(project_id),
                        "grantee_type": "employee",
                        "grantee_id": str(viewer_emp),
                        "effect": "allow",
                        "row_scope_mode": "all_rows",
                        "allowed_operations": ["read", "run", "export"],
                    }
                )
                dyn_no_code = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=viewer_acc.account_id,
                        employee_id=viewer_emp,
                        fn=lambda ctx, db, p: reports_service.render_dynamic_report(
                            ctx,
                            db,
                            p,
                            report_id=report_id,
                            parameter_values={},
                            box=box,
                            settings=settings,
                            clock=clock,
                        ),
                    )
                )
                dnc_map = {b.block_id: b for b in dyn_no_code.blocks}
                assert dnc_map["b_table"].status == "ok"
                assert dnc_map["b_metric"].status == "denied"
                assert dnc_map["b_metric"].rows == []

                with pytest.raises(AppError) as no_code_read_exc:
                    asyncio.run(
                        _run_service_as(
                            url,
                            tenant_a_db_url,
                            tenant_id=tenant_a.tenant_id,
                            tenant_code=tenant_a.code,
                            tenant_name=tenant_a.name,
                            account_id=viewer_acc.account_id,
                            employee_id=viewer_emp,
                            fn=lambda ctx, db, p: reports_service.get_report_snapshot(
                                ctx, db, p, report_id=report_id, publish_version=1
                            ),
                        )
                    )
                assert no_code_read_exc.value.code is ErrorCode.PERMISSION_DENIED

                # 5d. 行级范围收窄（all_rows -> 仅华东一城）：读取与导出静态快照均立即返回 403！
                _replace_ds_policy_for_viewer(
                    {
                        "project_id": str(project_id),
                        "grantee_type": "employee",
                        "grantee_id": str(viewer_emp),
                        "effect": "allow",
                        "row_scope_mode": "business_key",
                        "row_scope_config": {"column": "city", "values": ["华东一城"]},
                        "allowed_operations": ["read", "run", "code", "export"],
                    }
                )
                with pytest.raises(AppError) as narrow_read_exc:
                    asyncio.run(
                        _run_service_as(
                            url,
                            tenant_a_db_url,
                            tenant_id=tenant_a.tenant_id,
                            tenant_code=tenant_a.code,
                            tenant_name=tenant_a.name,
                            account_id=viewer_acc.account_id,
                            employee_id=viewer_emp,
                            fn=lambda ctx, db, p: reports_service.get_report_snapshot(
                                ctx, db, p, report_id=report_id, publish_version=1
                            ),
                        )
                    )
                assert narrow_read_exc.value.code is ErrorCode.PERMISSION_DENIED

                with pytest.raises(AppError) as narrow_exp_exc:
                    asyncio.run(
                        _run_service_as(
                            url,
                            tenant_a_db_url,
                            tenant_id=tenant_a.tenant_id,
                            tenant_code=tenant_a.code,
                            tenant_name=tenant_a.name,
                            account_id=viewer_acc.account_id,
                            employee_id=viewer_emp,
                            fn=lambda ctx, db, p: reports_service.export_report_snapshot(
                                ctx, db, p, report_id=report_id, publish_version=1, export_format="json", clock=clock
                            ),
                        )
                    )
                assert narrow_exp_exc.value.code is ErrorCode.PERMISSION_DENIED

                # 5e. 字段策略降权（price: plain -> mask）：读取静态快照立即返回 403！
                _replace_ds_policy_for_viewer(
                    {
                        "project_id": str(project_id),
                        "grantee_type": "employee",
                        "grantee_id": str(viewer_emp),
                        "effect": "allow",
                        "row_scope_mode": "all_rows",
                        "field_policies": {"price": "mask"},
                        "allowed_operations": ["read", "run", "code", "export"],
                    }
                )
                with pytest.raises(AppError) as mask_exc:
                    asyncio.run(
                        _run_service_as(
                            url,
                            tenant_a_db_url,
                            tenant_id=tenant_a.tenant_id,
                            tenant_code=tenant_a.code,
                            tenant_name=tenant_a.name,
                            account_id=viewer_acc.account_id,
                            employee_id=viewer_emp,
                            fn=lambda ctx, db, p: reports_service.get_report_snapshot(
                                ctx, db, p, report_id=report_id, publish_version=1
                            ),
                        )
                    )
                assert mask_exc.value.code is ErrorCode.PERMISSION_DENIED

                # 5f. 恢复数据集全权但将李华移出项目（撤项目读权）：读取与导出静态快照立即 403！
                _replace_ds_policy_for_viewer(
                    {
                        "project_id": None,
                        "grantee_type": "employee",
                        "grantee_id": str(viewer_emp),
                        "effect": "allow",
                        "row_scope_mode": "all_rows",
                        "allowed_operations": ["read", "run", "code", "export"],
                    }
                )
                rm_member = client.put(
                    f"{ANALYSIS}/projects/{project_id}/members",
                    headers=owner_headers,
                    json={"version": project_ver, "members": []},
                )
                assert rm_member.status_code == 200, rm_member.text

                with pytest.raises(AppError) as proj_revoked_exc:
                    asyncio.run(
                        _run_service_as(
                            url,
                            tenant_a_db_url,
                            tenant_id=tenant_a.tenant_id,
                            tenant_code=tenant_a.code,
                            tenant_name=tenant_a.name,
                            account_id=viewer_acc.account_id,
                            employee_id=viewer_emp,
                            fn=lambda ctx, db, p: reports_service.get_report_snapshot(
                                ctx, db, p, report_id=report_id, publish_version=1
                            ),
                        )
                    )
                assert proj_revoked_exc.value.code is ErrorCode.PERMISSION_DENIED

                # 5g. 排障只读会话禁止读取与导出静态快照（403）
                with pytest.raises(AppError) as support_snap_exc:
                    asyncio.run(
                        _run_service_as(
                            url,
                            tenant_a_db_url,
                            tenant_id=tenant_a.tenant_id,
                            tenant_code=tenant_a.code,
                            tenant_name=tenant_a.name,
                            account_id=owner_acc.account_id,
                            employee_id=owner_emp,
                            support_session=True,
                            fn=lambda ctx, db, p: reports_service.get_report_snapshot(
                                ctx, db, p, report_id=report_id, publish_version=1
                            ),
                        )
                    )
                assert support_snap_exc.value.code is ErrorCode.PERMISSION_DENIED

                # 6. 跨租户隔离：租户 B 不可访问租户 A 的静态快照（404）
                with pytest.raises(AppError) as cross_tenant_exc:
                    asyncio.run(
                        _run_service_as(
                            url,
                            tenant_b_db_url,
                            tenant_id=tenant_b.tenant_id,
                            tenant_code=tenant_b.code,
                            tenant_name=tenant_b.name,
                            account_id=tenant_b_acc.account_id,
                            employee_id=tenant_b_emp,
                            fn=lambda ctx, db, p: reports_service.get_report_snapshot(
                                ctx, db, p, report_id=report_id, publish_version=1
                            ),
                        )
                    )
                assert cross_tenant_exc.value.code is ErrorCode.NOT_FOUND

                # 核对快照列表与发布/写入审计事件
                snap_list = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: reports_service.list_report_snapshots(ctx, db, p, report_id=report_id),
                    )
                )
                assert len(snap_list.items) == 1
                assert snap_list.items[0].publish_version == 1
                assert snap_list.items[0].snapshot_sha256 == snap_v1_sha

                eng = create_engine(tenant_a_db_url, poolclass=NullPool)
                try:
                    with eng.connect() as conn:
                        actions = set(
                            conn.execute(
                                sa.select(TenantAuditEvent.action).where(
                                    TenantAuditEvent.action.in_(
                                        [
                                            TenantAuditAction.ANALYSIS_REPORT_WRITE.value,
                                            TenantAuditAction.ANALYSIS_REPORT_PUBLISH.value,
                                        ]
                                    )
                                )
                            ).scalars()
                        )
                        assert actions == {
                            TenantAuditAction.ANALYSIS_REPORT_WRITE.value,
                            TenantAuditAction.ANALYSIS_REPORT_PUBLISH.value,
                        }
                finally:
                    eng.dispose()
        finally:
            asyncio.run(cleanup_golden_sample(sample))


# ---------------------------------------------------------------------------
# 4. 报告 CRUD 权限边界、多版本发布、归档项目阻断与缺 export 权限禁止静态发布
# ---------------------------------------------------------------------------


def test_report_crud_isolation_archived_project_and_missing_export_permission_publish_block(
    platform_admin_url: str,
) -> None:
    """真实 PG18 验证独立/项目报告 CRUD、乐观锁、缺失 export 禁发静态快照、归档项目禁发与多版本快照共存。"""
    with temporary_platform_database(platform_admin_url) as (_, url):
        sample = asyncio.run(build_golden_sample(url))
        tenant_a = sample.tenants["A"]
        tenant_a_db_url = make_url(url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
        settings = _make_settings(url, secrets.token_hex(32), generate_encryption_key())
        box = SecretBox(settings.config_encryption_key.get_secret_value())
        clock = _fixed_clock(datetime(2026, 12, 15, 16, 0, 0, tzinfo=UTC))

        owner_acc = sample.accounts["赵磊"]
        owner_emp = owner_acc.employee_ids_by_tenant["A"]
        other_acc = sample.accounts["王芳"]
        other_emp = other_acc.employee_ids_by_tenant["A"]

        _grant_tenant_role(
            tenant_a_db_url,
            employee_id=owner_emp,
            department_id=tenant_a.departments["sales_1"],
            permission_codes=[
                ANALYSIS_DATASET_READ,
                ANALYSIS_DATASET_MANAGE,
                ANALYSIS_CANVAS_READ,
                ANALYSIS_CANVAS_MANAGE,
                ANALYSIS_CANVAS_EXECUTE,
            ],
        )
        _grant_tenant_role(
            tenant_a_db_url,
            employee_id=other_emp,
            department_id=tenant_a.departments["sales_1"],
            permission_codes=[ANALYSIS_DATASET_READ, ANALYSIS_CANVAS_READ],
        )

        app = create_app(settings=settings)
        try:
            with TestClient(app, base_url="https://testserver") as client:
                owner_headers = _auth(_login_tenant(client, username=owner_acc.username, tenant_id=tenant_a.tenant_id))

                proj_resp = client.post(
                    f"{ANALYSIS}/projects",
                    headers=owner_headers,
                    json={"name": "报告归档与权限校验项目", "members": []},
                )
                assert proj_resp.status_code == 200, proj_resp.text
                project_id = UUID(proj_resp.json()["id"])
                project_ver = int(proj_resp.json()["version"])

                # 数据集先只授 read/run（故意不授 export）
                ds_id, ds_ver = _create_file_dataset_via_api(
                    client,
                    owner_headers,
                    name="无导出权测试集",
                    project_id=str(project_id),
                    csv_text="city,store,price\n华东一城,门店一,55.0\n",
                    policies=[
                        {
                            "project_id": str(project_id),
                            "grantee_type": "employee",
                            "grantee_id": str(owner_emp),
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "allowed_operations": ["read", "run", "edit"],
                        }
                    ],
                )
                ds_ver = int(
                    client.get(f"{ANALYSIS}/datasets/{ds_id}/policies", headers=owner_headers).json()["version"]
                )

                cv_resp = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=owner_headers,
                    json={
                        "name": "基础汇总画布",
                        "project_id": str(project_id),
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {"id": "src", "type": "dataset", "config_version": 1, "config": {"dataset_id": ds_id}},
                                {
                                    "id": "agg",
                                    "type": "aggregate",
                                    "config_version": 1,
                                    "config": {
                                        "groups": ["city"],
                                        "measures": [{"op": "sum", "column": "price", "alias": "total"}],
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
                assert cv_resp.status_code == 200, cv_resp.text
                cv_id = UUID(cv_resp.json()["id"])

                # 1. 创建独立报告：王芳无 manage 权且非创建者不可读取（404）与列表不可见
                standalone_rpt = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: reports_service.create_report(
                            ctx,
                            db,
                            p,
                            payload=dto.ReportCreate(
                                title="个人独立报告",
                                blocks=[dto.ReportBlock(block_id="b1", block_type="text", content="个人分析说明")],
                            ),
                            clock=clock,
                        ),
                    )
                )
                with pytest.raises(AppError) as other_read_exc:
                    asyncio.run(
                        _run_service_as(
                            url,
                            tenant_a_db_url,
                            tenant_id=tenant_a.tenant_id,
                            tenant_code=tenant_a.code,
                            tenant_name=tenant_a.name,
                            account_id=other_acc.account_id,
                            employee_id=other_emp,
                            fn=lambda ctx, db, p: reports_service.get_report(ctx, db, p, report_id=standalone_rpt.id),
                        )
                    )
                assert other_read_exc.value.code is ErrorCode.NOT_FOUND

                other_list = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=other_acc.account_id,
                        employee_id=other_emp,
                        fn=lambda ctx, db, p: reports_service.list_reports(ctx, db, p, standalone_only=True),
                    )
                )
                assert other_list.items == []

                # 独立报告更新乐观锁冲突 -> 正常更新 -> 删除
                with pytest.raises(AppError) as rpt_conflict:
                    asyncio.run(
                        _run_service_as(
                            url,
                            tenant_a_db_url,
                            tenant_id=tenant_a.tenant_id,
                            tenant_code=tenant_a.code,
                            tenant_name=tenant_a.name,
                            account_id=owner_acc.account_id,
                            employee_id=owner_emp,
                            fn=lambda ctx, db, p: reports_service.update_report(
                                ctx,
                                db,
                                p,
                                report_id=standalone_rpt.id,
                                payload=dto.ReportUpdate(version=99, title="冲突标题"),
                                clock=clock,
                            ),
                        )
                    )
                assert rpt_conflict.value.code is ErrorCode.OBJECT_VERSION_CONFLICT

                upd_standalone = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: reports_service.update_report(
                            ctx,
                            db,
                            p,
                            report_id=standalone_rpt.id,
                            payload=dto.ReportUpdate(
                                version=1, title="个人独立报告修订版", mode=AnalysisReportMode.STATIC
                            ),
                            clock=clock,
                        ),
                    )
                )
                assert upd_standalone.version == 2
                del_res = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: reports_service.delete_report(
                            ctx, db, p, report_id=standalone_rpt.id, version=2, clock=clock
                        ),
                    )
                )
                assert del_res.id == standalone_rpt.id

                # 2. 项目内报告：缺少 export 权限时，静态发布返回 403；补齐 export 后可先后发布 v1 与 v2
                proj_rpt = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: reports_service.create_report(
                            ctx,
                            db,
                            p,
                            payload=dto.ReportCreate(
                                title="项目静态报告",
                                project_id=project_id,
                                mode=AnalysisReportMode.STATIC,
                                blocks=[
                                    dto.ReportBlock(
                                        block_id="b_agg",
                                        block_type="canvas_chart",
                                        title="城市金额柱状图",
                                        canvas_id=cv_id,
                                        node_id="agg",
                                        port="output",
                                    )
                                ],
                            ),
                            clock=clock,
                        ),
                    )
                )

                with pytest.raises(AppError) as no_exp_pub:
                    asyncio.run(
                        _run_service_as(
                            url,
                            tenant_a_db_url,
                            tenant_id=tenant_a.tenant_id,
                            tenant_code=tenant_a.code,
                            tenant_name=tenant_a.name,
                            account_id=owner_acc.account_id,
                            employee_id=owner_emp,
                            fn=lambda ctx, db, p: reports_service.publish_static_report(
                                ctx,
                                db,
                                p,
                                report_id=proj_rpt.id,
                                payload=dto.ReportPublishRequest(version=1),
                                box=box,
                                settings=settings,
                                clock=clock,
                            ),
                        )
                    )
                assert no_exp_pub.value.code is ErrorCode.PERMISSION_DENIED

                # 授予 export 权限后发布 v1，再追加批次发布 v2，校验 v1/v2 各自独立冻结
                grant_exp = client.put(
                    f"{ANALYSIS}/datasets/{ds_id}/policies",
                    headers=owner_headers,
                    json={
                        "version": ds_ver,
                        "policies": [
                            {
                                "project_id": str(project_id),
                                "grantee_type": "employee",
                                "grantee_id": str(owner_emp),
                                "effect": "allow",
                                "row_scope_mode": "all_rows",
                                "allowed_operations": ["read", "run", "edit", "export"],
                            }
                        ],
                    },
                )
                assert grant_exp.status_code == 200, grant_exp.text
                ds_ver += 1

                s1 = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: reports_service.publish_static_report(
                            ctx,
                            db,
                            p,
                            report_id=proj_rpt.id,
                            payload=dto.ReportPublishRequest(version=1, publish_note="首版"),
                            box=box,
                            settings=settings,
                            clock=clock,
                        ),
                    )
                )
                assert s1.publish_version == 1
                assert s1.frozen_blocks[0].rows[0]["total"] == pytest.approx(55.0)

                app_b2 = client.post(
                    f"{ANALYSIS}/datasets/{ds_id}/batches",
                    headers=owner_headers,
                    json={
                        "expected_version": ds_ver,
                        "original_filename": "b2.csv",
                        "batch_label": "第二批",
                        "xlsx": _b64("city,store,price\n华东一城,门店二,45.0\n"),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": [
                            {"index": 1, "name": "city", "kind": "dimension"},
                            {"index": 2, "name": "store", "kind": "dimension"},
                            {"index": 3, "name": "price", "kind": "measure"},
                        ],
                    },
                )
                assert app_b2.status_code == 200, app_b2.text

                s2 = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: reports_service.publish_static_report(
                            ctx,
                            db,
                            p,
                            report_id=proj_rpt.id,
                            payload=dto.ReportPublishRequest(version=1, publish_note="次版"),
                            box=box,
                            settings=settings,
                            clock=clock,
                        ),
                    )
                )
                assert s2.publish_version == 2
                assert s2.frozen_blocks[0].rows[0]["total"] == pytest.approx(100.0)
                assert s1.snapshot_sha256 != s2.snapshot_sha256

                # 归档项目后，禁止再修改或发布静态报告（403），但仍可读取已发布的 v1 / v2 快照
                arch = client.patch(
                    f"{ANALYSIS}/projects/{project_id}",
                    headers=owner_headers,
                    json={"version": project_ver, "status": "archived"},
                )
                assert arch.status_code == 200, arch.text

                with pytest.raises(AppError) as arch_pub_exc:
                    asyncio.run(
                        _run_service_as(
                            url,
                            tenant_a_db_url,
                            tenant_id=tenant_a.tenant_id,
                            tenant_code=tenant_a.code,
                            tenant_name=tenant_a.name,
                            account_id=owner_acc.account_id,
                            employee_id=owner_emp,
                            fn=lambda ctx, db, p: reports_service.publish_static_report(
                                ctx,
                                db,
                                p,
                                report_id=proj_rpt.id,
                                payload=dto.ReportPublishRequest(version=1, publish_note="归档后发布"),
                                box=box,
                                settings=settings,
                                clock=clock,
                            ),
                        )
                    )
                assert arch_pub_exc.value.code is ErrorCode.PERMISSION_DENIED

                still_s1 = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: reports_service.get_report_snapshot(
                            ctx, db, p, report_id=proj_rpt.id, publish_version=1
                        ),
                    )
                )
                assert still_s1.snapshot_sha256 == s1.snapshot_sha256
                assert still_s1.frozen_blocks[0].rows[0]["total"] == pytest.approx(55.0)
        finally:
            asyncio.run(cleanup_golden_sample(sample))
