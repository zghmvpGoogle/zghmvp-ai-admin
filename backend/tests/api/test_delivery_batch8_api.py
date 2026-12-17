"""第 8 批交付整改（#421：BL-009A / BL-009C / BL-028 / BL-029 / BL-031 / BL-032A）真实 PG18 API 端到端回归测试。

严格使用真实 PG18 + FastAPI TestClient + 模拟供应商（FunctionModel，绝不调用真实外部模型），覆盖：
1. BL-009A：报告受控图片上传校验（拒 SVG/伪装文件）、暂存仅本人可预览、独立 image 块与富文本内嵌图绑定、
   发布不可变静态快照冻结 images[].sha256 与 brand_style、编辑删图/换 Logo 后历史快照图片仍受保护、
   HTML/MD/JSON 导出内嵌与 SHA-256 证据、撤权阻断；以及公开外链短时签名图片票据完整防绕过回归
   （裸链接 403 且 view_count=0、主响应计次签发短时票据、末次合法浏览可拉图、跨链接复用 403、
   超 300s 过期拒绝、撤销/关策略立即阻断、快照 sha256 缺失 Fail-Fast 拒绝）；
2. BL-009C：多分支画布结构化锚点绑定（branch_anchor_node_id / branch_anchor_port / source_task_id），
   goal 绝不拼接发现标题，首步新节点强绑指定锚点且原分支与正式画布不动；未采纳工作副本发现可继续分支但
   append-finding 必须返回 422 finding_working_copy_not_saved；已入正式画布且子图一致的发现可新建/追加报告草稿，
   画布升版返回 409 finding_canvas_version_stale，无依据事实结论返回 422 ai_conclusion_missing_evidence_binding；
3. BL-028 & BL-029：v7 核准 AI 模型驱动仪表盘提案（外发仅含 C/N/F/K/P/G 脱敏代号，零真实名称与数据行，
   auto_saved=False 零落库、12 列无重叠排布、model_access_level=none 预检阻断记 dashboard_propose 审计、
   调用中画布升版重验拦截）；仪表盘多值 linkage_filters 精准联动筛选与 can_interact=False 403；
4. BL-031 & BL-032A：品牌样式 CRUD + Logo 历史保护；另存为模板严审 can_edit & can_reshare 并剥离私有图片/带值结论/依据；
   模板自有图片归属校验、克隆新建报告及事务失败磁盘清理；模板绑定 auto_report 定时调度触发 pending_review 并在人工审批后
   原子创建新报告 + v1 不可变快照；撤权在模板列表/详情/图片/新建/调度一致生效；
   工作台概览正向非空、损坏数据隔离、撤权实时隐藏与计数归零。
"""

from __future__ import annotations

import asyncio
import base64
import json
import secrets
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from pydantic import SecretStr
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart, UserPromptPart
from pydantic_ai.models import Model
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.usage import RequestUsage
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from app.ai.gateway import ResolvedModelTarget
from app.ai.providers import build_provider_key_aad
from app.auth.guard import get_clock
from app.auth.permissions import (
    ANALYSIS_CANVAS_EXECUTE,
    ANALYSIS_CANVAS_MANAGE,
    ANALYSIS_CANVAS_READ,
    ANALYSIS_DATASET_READ,
)
from app.core.ai_deps import get_ai_inner_model_builder
from app.core.config_registry import ANALYSIS_MODEL_ACCESS_LEVELS_KEY
from app.core.secret_box import SecretBox, generate_encryption_key
from app.core.settings import AppEnv, Settings
from app.db.ai_enums import AiProviderCode, AiScene
from app.db.platform.accounts import PlatformAdmin
from app.db.platform.ai import AiModel, AiPlatformSceneRoute, AiProvider
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.tenant.analysis import (
    AnalysisAutonomousTask,
    AnalysisDashboard,
    AnalysisModelAccessRecord,
    AnalysisReportSnapshot,
    AnalysisShareLink,
)
from app.main import create_app
from app.modules.analysis import report_templates_service
from app.tenancy import dispose_all_tenant_engines
from tests.ai_overrides import set_ai_override
from tests.api.test_analysis_chat import ANALYSIS, set_tenant_model_tier_grants
from tests.api.test_analysis_phase4_shares import (
    _find_platform_admin_username,
    _login_platform,
    _set_platform_sharing_modes,
    _set_tenant_sharing_modes,
)
from tests.api.test_analysis_projects_and_policies_api import _grant_tenant_role
from tests.api.test_q2_01_autonomous_model_decision_api import _headers, _login_tenant
from tests.conftest import TEST_STORAGE_ROOT, temporary_platform_database
from tests.fixtures.permission_matrix_sample import build_golden_sample, cleanup_golden_sample


def _replace_internal_shares(
    client: TestClient,
    hdr: dict[str, str],
    *,
    asset_type: str,
    asset_id: str,
    items: list[dict[str, Any]],
) -> None:
    cur = client.get(f"{ANALYSIS}/internal-shares/{asset_type}/{asset_id}", headers=hdr)
    assert cur.status_code == 200, cur.text
    ver = int(cur.json()["asset_version"])
    r = client.put(
        f"{ANALYSIS}/internal-shares/{asset_type}/{asset_id}",
        headers=hdr,
        json={"expected_version": ver, "items": items},
    )
    assert r.status_code == 200, r.text


def _tenant_db_url(platform_url: str, db_name: str) -> str:
    return make_url(platform_url).set(database=db_name).render_as_string(hide_password=False)


# 1x1 合法透明 PNG（通过字节头与 Pillow 完整性校验）
_VALID_PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)
_VALID_PNG_2_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)
_PUBLIC_SHARE_PREFIX = "/api/v1/public/analysis-shares"


def _csv_b64(rows: list[str]) -> str:
    return base64.b64encode("\n".join(rows).encode("utf-8")).decode("ascii")


def _set_tenant_model_access_levels(client: TestClient, hdr: dict[str, str], raw_levels: str) -> None:
    get_r = client.get("/api/v1/tenant/settings", headers=hdr)
    assert get_r.status_code == 200, get_r.text
    version = int(get_r.json()["config_version"])
    r = client.put(
        "/api/v1/tenant/settings",
        headers=hdr,
        json={
            "expected_version": version,
            "changes": [{"key": ANALYSIS_MODEL_ACCESS_LEVELS_KEY, "action": "set", "value": raw_levels}],
        },
    )
    assert r.status_code == 200, r.text


async def _seed_v7_ai_routes(platform_url: str, *, enc_key: str) -> tuple[UUID, UUID]:
    engine = create_platform_engine(platform_url)
    factory = create_platform_session_factory(engine)
    box = SecretBox(enc_key)
    try:
        async with factory() as s, s.begin():
            adm = (await s.scalars(sa.select(PlatformAdmin).limit(1))).first()
            assert adm is not None
            adm_id = adm.account_id
            s.add_all(
                [
                    AiProvider(
                        provider_code=AiProviderCode.DEEPSEEK,
                        enabled=True,
                        api_key_ciphertext=box.encrypt(
                            "sk-test-batch8-primary-1234",
                            aad=build_provider_key_aad(AiProviderCode.DEEPSEEK, tenant_id=None),
                        ),
                        key_last4="1234",
                        version=1,
                        updated_by_account_id=adm_id,
                    ),
                    AiProvider(
                        provider_code=AiProviderCode.DASHSCOPE_CN,
                        enabled=True,
                        api_key_ciphertext=box.encrypt(
                            "sk-test-batch8-backup-5678",
                            aad=build_provider_key_aad(AiProviderCode.DASHSCOPE_CN, tenant_id=None),
                        ),
                        key_last4="5678",
                        version=1,
                        updated_by_account_id=adm_id,
                    ),
                ]
            )
            primary = AiModel(
                provider_code=AiProviderCode.DEEPSEEK,
                model_name="deepseek-chat",
                display_name="DeepSeek 主模型",
                input_price_per_million=Decimal("10.0"),
                output_price_per_million=Decimal("20.0"),
                enabled=True,
                version=1,
                updated_by_account_id=adm_id,
            )
            backup = AiModel(
                provider_code=AiProviderCode.DASHSCOPE_CN,
                model_name="qwen-plus",
                display_name="通义备选模型",
                input_price_per_million=Decimal("10.0"),
                output_price_per_million=Decimal("20.0"),
                enabled=True,
                version=1,
                updated_by_account_id=adm_id,
            )
            s.add_all([primary, backup])
            await s.flush()
            await s.execute(sa.text("UPDATE plans SET ai_requests_per_user_per_minute = 300"))
            for scene in AiScene:
                s.add(
                    AiPlatformSceneRoute(
                        scene=scene,
                        primary_model_id=primary.id,
                        backup_model_id=backup.id,
                        prompt_version="v7" if scene is AiScene.ANALYSIS_CHAT else "v1",
                        version=1,
                        updated_by_account_id=adm_id,
                    )
                )
            return primary.id, backup.id
    finally:
        await engine.dispose()


def _create_sales_dataset(
    client: TestClient,
    hdr: dict[str, str],
    *,
    name: str,
    project_id: str | None = None,
) -> str:
    body: dict[str, Any] = {
        "name": name,
        "original_filename": f"{name}.csv",
        "batch_label": "第一批",
        "xlsx": _csv_b64(
            [
                "region,brand,price",
                "华东,华为,120",
                "华东,小米,180",
                "华北,华为,210",
                "华北,苹果,300",
                "华南,小米,150",
                "华南,华为,240",
            ]
        ),
        "sheet": "CSV",
        "file_format": "csv",
        "selected_columns": [
            {"index": 1, "name": "region", "kind": "dimension"},
            {"index": 2, "name": "brand", "kind": "dimension"},
            {"index": 3, "name": "price", "kind": "measure"},
        ],
    }
    if project_id is not None:
        body["project_id"] = project_id
    r = client.post(f"{ANALYSIS}/datasets/file", headers=hdr, json=body)
    assert r.status_code == 200, r.text
    return str(r.json()["id"])


def _grant_dataset_full_policy(
    client: TestClient,
    hdr: dict[str, str],
    *,
    dataset_id: str,
    employee_ids: list[str],
    model_access_level: str = "summary",
    version: int = 1,
) -> int:
    policies = [
        {
            "effect": "allow",
            "grantee_type": "employee",
            "grantee_id": emp_id,
            "row_scope_mode": "all_rows",
            "row_scope_config": {},
            "field_policies": {},
            "allowed_operations": ["read", "run", "export", "combine", "code"],
            "model_access_level": model_access_level,
        }
        for emp_id in employee_ids
    ]
    r = client.put(
        f"{ANALYSIS}/datasets/{dataset_id}/policies",
        headers=hdr,
        json={"version": version, "policies": policies},
    )
    assert r.status_code == 200, r.text
    return int(r.json().get("dataset_version", version + 1))


def _create_agg_canvas(
    client: TestClient,
    hdr: dict[str, str],
    *,
    name: str,
    dataset_id: str,
    project_id: str | None = None,
) -> str:
    payload: dict[str, Any] = {
        "name": name,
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
                        "groups": ["region"],
                        "measures": [{"op": "sum", "column": "price", "alias": "total_price"}],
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
        "parameters": [],
    }
    if project_id is not None:
        payload["project_id"] = project_id
    r = client.post(f"{ANALYSIS}/canvases", headers=hdr, json=payload)
    assert r.status_code == 200, r.text
    return str(r.json()["id"])


def test_bl009a_report_images_snapshot_retention_export_and_public_share_tickets(
    platform_admin_url: str,
) -> None:
    """BL-009A：报告受控图片、快照冻结与历史保护、导出内嵌，以及公开外链短时签名图片票据防绕过全链路回归。"""
    enc_key = generate_encryption_key()
    current_time = [datetime(2026, 12, 17, 10, 0, 0, tzinfo=UTC)]

    with temporary_platform_database(platform_admin_url) as (_db_name, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        settings = Settings(
            platform_database_url=SecretStr(p_url),
            token_signing_key=SecretStr(secrets.token_hex(32)),
            config_encryption_key=SecretStr(enc_key),
            app_env=AppEnv.TEST,
            file_storage_root=TEST_STORAGE_ROOT,
        )
        app = create_app(settings=settings)
        app.dependency_overrides[get_clock] = lambda: lambda: current_time[0]
        tenant_a = sample.tenants["A"]
        tenant_a_db_url = _tenant_db_url(p_url, tenant_a.database_name)
        tenant_a_dept_id = next(iter(tenant_a.departments.values()))
        try:
            with TestClient(app, base_url="https://testserver") as client:
                admin_tok = _login_tenant(
                    client, username=tenant_a.initial_admin_username, tenant_id=tenant_a.tenant_id
                )
                admin_hdr = _headers(admin_tok)
                admin_emp_id = str(
                    client.get("/api/v1/session/me", headers=admin_hdr).json()["employee"]["employee_id"]
                )

                # 准备第二位普通员工作为被分享查看者（无 MANAGE，仅 READ / EXECUTE）
                viewer_acct = sample.accounts["李华"]
                viewer_emp_id = viewer_acct.employee_ids_by_tenant["A"]
                _grant_tenant_role(
                    tenant_a_db_url,
                    employee_id=viewer_emp_id,
                    department_id=tenant_a_dept_id,
                    permission_codes=[ANALYSIS_CANVAS_READ, ANALYSIS_CANVAS_EXECUTE, ANALYSIS_DATASET_READ],
                )
                viewer_tok = _login_tenant(client, username=viewer_acct.username, tenant_id=tenant_a.tenant_id)
                viewer_hdr = _headers(viewer_tok)

                ds_id = _create_sales_dataset(client, admin_hdr, name="报告插图销售表")
                _grant_dataset_full_policy(
                    client,
                    admin_hdr,
                    dataset_id=ds_id,
                    employee_ids=[admin_emp_id, str(viewer_emp_id)],
                )
                canvas_id = _create_agg_canvas(client, admin_hdr, name="报告插图画布", dataset_id=ds_id)

                # 1. 受控图片上传：拒绝 SVG 与伪装 PNG；合法 PNG 成功并仅本人可预览暂存图
                svg_r = client.post(
                    f"{ANALYSIS}/reports/images",
                    headers=admin_hdr,
                    files={"file": ("evil.svg", b"<svg onload='alert(1)'></svg>", "image/svg+xml")},
                )
                assert svg_r.status_code == 422, svg_r.text
                fake_png_r = client.post(
                    f"{ANALYSIS}/reports/images",
                    headers=admin_hdr,
                    files={"file": ("fake.png", b"not-a-real-png-binary", "image/png")},
                )
                assert fake_png_r.status_code == 422, fake_png_r.text

                up_block = client.post(
                    f"{ANALYSIS}/reports/images",
                    headers=admin_hdr,
                    files={"file": ("chart1.png", _VALID_PNG_BYTES, "image/png")},
                )
                assert up_block.status_code == 200, up_block.text
                block_img_id = str(up_block.json()["file_id"])

                up_inline = client.post(
                    f"{ANALYSIS}/reports/images",
                    headers=admin_hdr,
                    files={"file": ("inline1.png", _VALID_PNG_2_BYTES, "image/png")},
                )
                assert up_inline.status_code == 200, up_inline.text
                inline_img_id = str(up_inline.json()["file_id"])

                up_logo1 = client.post(
                    f"{ANALYSIS}/reports/images",
                    headers=admin_hdr,
                    files={"file": ("logo1.png", _VALID_PNG_BYTES, "image/png")},
                )
                assert up_logo1.status_code == 200, up_logo1.text
                logo1_id = str(up_logo1.json()["file_id"])

                # 暂存预览仅本人可看，他人 404
                own_staged = client.get(f"{ANALYSIS}/reports/images/{block_img_id}", headers=admin_hdr)
                assert own_staged.status_code == 200
                assert own_staged.content == _VALID_PNG_BYTES
                other_staged = client.get(f"{ANALYSIS}/reports/images/{block_img_id}", headers=viewer_hdr)
                assert other_staged.status_code == 404

                # 配置租户品牌样式与 Logo v1
                brand_put = client.put(
                    f"{ANALYSIS}/reports/brand-settings",
                    headers=admin_hdr,
                    json={
                        "header_title": "集团经营周报品牌头",
                        "header_subtitle": "财务分析部",
                        "footer_text": "机密仅限授权查阅",
                        "accent_color": "#0F766E",
                        "header_bg_color": "#F0FDFA",
                        "theme_preset": "executive",
                        "logo_file_id": logo1_id,
                        "version": 1,
                    },
                )
                assert brand_put.status_code == 200, brand_put.text

                # 2. 创建含 image 块、富文本内嵌图与数据块的报告并发布 v1 不可变快照
                inline_html = (
                    f'<p>区域趋势图如下：</p><figure data-rich-text-image="true" '
                    f'data-file-id="{inline_img_id}" data-alt="趋势内嵌图"></figure>'
                )
                rep_r = client.post(
                    f"{ANALYSIS}/reports",
                    headers=admin_hdr,
                    json={
                        "title": "图文并茂经营报告",
                        "mode": "static",
                        "blocks": [
                            {"block_id": "t1", "block_type": "text", "title": "概述", "content": inline_html},
                            {
                                "block_id": "img1",
                                "block_type": "image",
                                "title": "核心截图",
                                "image_file_id": block_img_id,
                                "image_alt": "核心区域分布",
                                "image_caption": "图 1 核心区域",
                            },
                            {
                                "block_id": "tbl1",
                                "block_type": "canvas_table",
                                "title": "区域汇总",
                                "canvas_id": canvas_id,
                                "node_id": "agg",
                                "port": "output",
                            },
                        ],
                    },
                )
                assert rep_r.status_code == 200, rep_r.text
                report_id = str(rep_r.json()["id"])

                pub_r = client.post(
                    f"{ANALYSIS}/reports/{report_id}/publish",
                    headers=admin_hdr,
                    json={"version": 1, "publish_note": "首版封存"},
                )
                assert pub_r.status_code == 200, pub_r.text
                snap_ev = pub_r.json()["evidence"]
                assert len(snap_ev["images"]) == 2
                assert snap_ev["brand_style"]["logo_file_id"] == logo1_id
                assert len(snap_ev["brand_style"]["logo_sha256"]) == 64

                # 3. 更新报告删除原 image 块并更换租户品牌 Logo，验证历史 v1 快照图片与旧 Logo 均完整保留可读
                up_logo2 = client.post(
                    f"{ANALYSIS}/reports/images",
                    headers=admin_hdr,
                    files={"file": ("logo2.png", _VALID_PNG_2_BYTES, "image/png")},
                )
                assert up_logo2.status_code == 200, up_logo2.text
                logo2_id = str(up_logo2.json()["file_id"])

                upd_rep = client.put(
                    f"{ANALYSIS}/reports/{report_id}",
                    headers=admin_hdr,
                    json={
                        "version": 1,
                        "blocks": [
                            {"block_id": "t1", "block_type": "text", "title": "新版纯文字", "content": "<p>已删图</p>"},
                            {
                                "block_id": "tbl1",
                                "block_type": "canvas_table",
                                "title": "区域汇总",
                                "canvas_id": canvas_id,
                                "node_id": "agg",
                                "port": "output",
                            },
                        ],
                    },
                )
                assert upd_rep.status_code == 200, upd_rep.text

                brand_put2 = client.put(
                    f"{ANALYSIS}/reports/brand-settings",
                    headers=admin_hdr,
                    json={
                        "header_title": "集团经营周报品牌头v2",
                        "accent_color": "#1D4ED8",
                        "header_bg_color": "#F8FAFC",
                        "theme_preset": "classic",
                        "logo_file_id": logo2_id,
                        "version": 2,
                    },
                )
                assert brand_put2.status_code == 200, brand_put2.text

                # v1 快照图片与旧 Logo 仍可读且带严格缓存与 nosniff 头
                snap_img_dl = client.get(
                    f"{ANALYSIS}/reports/{report_id}/images/{block_img_id}?publish_version=1",
                    headers=admin_hdr,
                )
                assert snap_img_dl.status_code == 200
                assert snap_img_dl.content == _VALID_PNG_BYTES
                assert snap_img_dl.headers.get("cache-control") == "private, no-store"
                assert snap_img_dl.headers.get("x-content-type-options") == "nosniff"

                old_logo_dl = client.get(
                    f"{ANALYSIS}/reports/brand-settings/logo?file_id={logo1_id}",
                    headers=admin_hdr,
                )
                assert old_logo_dl.status_code == 200
                assert old_logo_dl.content == _VALID_PNG_BYTES

                # 导出 HTML / MD / JSON 均包含校验后的受控图片与品牌页眉
                exp_html = client.get(
                    f"{ANALYSIS}/reports/{report_id}/snapshots/1/export?export_format=html",
                    headers=admin_hdr,
                )
                assert exp_html.status_code == 200, exp_html.text
                b64_png = base64.b64encode(_VALID_PNG_BYTES).decode("ascii")
                assert f"data:image/png;base64,{b64_png}" in exp_html.text
                assert "集团经营周报品牌头" in exp_html.text

                exp_md = client.get(
                    f"{ANALYSIS}/reports/{report_id}/snapshots/1/export?export_format=md",
                    headers=admin_hdr,
                )
                assert exp_md.status_code == 200, exp_md.text
                assert f"report-image://{block_img_id}" in exp_md.text

                # 4. 内部细粒度分享与撤权阻断快照图片下载
                _replace_internal_shares(
                    client,
                    admin_hdr,
                    asset_type="report",
                    asset_id=report_id,
                    items=[
                        {
                            "grantee_type": "employee",
                            "grantee_id": str(viewer_emp_id),
                            "can_view": True,
                            "can_run": True,
                        }
                    ],
                )
                # 同时授予画布读权（静态快照复核需要）
                _replace_internal_shares(
                    client,
                    admin_hdr,
                    asset_type="canvas",
                    asset_id=canvas_id,
                    items=[
                        {
                            "grantee_type": "employee",
                            "grantee_id": str(viewer_emp_id),
                            "can_view": True,
                            "can_run": True,
                        }
                    ],
                )
                viewer_img_ok = client.get(
                    f"{ANALYSIS}/reports/{report_id}/images/{block_img_id}?publish_version=1",
                    headers=viewer_hdr,
                )
                assert viewer_img_ok.status_code == 200, viewer_img_ok.text

                # 撤销报告分享后立即拒收
                _replace_internal_shares(client, admin_hdr, asset_type="report", asset_id=report_id, items=[])
                viewer_img_revoked = client.get(
                    f"{ANALYSIS}/reports/{report_id}/images/{block_img_id}?publish_version=1",
                    headers=viewer_hdr,
                )
                assert viewer_img_revoked.status_code in {403, 404}

                # 5. Codex 预审专项：公开外链短时签名图片票据完整防绕过回归
                plat_user = _find_platform_admin_username(p_url)
                plat_tok = _login_platform(client, username=plat_user)
                plat_hdr = _headers(plat_tok)
                _set_platform_sharing_modes(client, plat_hdr, "link")
                _set_tenant_sharing_modes(client, admin_hdr, "link")

                # 创建 Link A（max_views=1）与 Link B（max_views=5）
                exp_iso = (current_time[0] + timedelta(hours=24)).isoformat()
                link_a_r = client.post(
                    f"{ANALYSIS}/share-links",
                    headers=admin_hdr,
                    json={
                        "target_kind": "report_snapshot",
                        "target_id": report_id,
                        "target_version": 1,
                        "expires_at": exp_iso,
                        "max_views": 1,
                    },
                )
                assert link_a_r.status_code == 200, link_a_r.text
                link_a = link_a_r.json()
                token_a = str(link_a["share_token"])
                link_a_id = UUID(link_a["item"]["id"])

                link_b_r = client.post(
                    f"{ANALYSIS}/share-links",
                    headers=admin_hdr,
                    json={
                        "target_kind": "report_snapshot",
                        "target_id": report_id,
                        "target_version": 1,
                        "expires_at": exp_iso,
                        "max_views": 5,
                    },
                )
                assert link_b_r.status_code == 200, link_b_r.text
                link_b = link_b_r.json()
                token_b = str(link_b["share_token"])
                link_b_id = UUID(link_b["item"]["id"])

                # 5a. 严禁新增未签定的独立公开图片路由：任何裸路径访问直接 404 且 view_count 严格保持 0
                bare_img = client.get(f"{_PUBLIC_SHARE_PREFIX}/{tenant_a.code}/{token_a}/images/{block_img_id}")
                assert bare_img.status_code == 404, bare_img.text

                eng_t = create_engine(tenant_a_db_url, poolclass=NullPool)
                try:
                    with eng_t.connect() as conn:
                        vc0 = conn.execute(
                            sa.select(AnalysisShareLink.view_count).where(AnalysisShareLink.id == link_a_id)
                        ).scalar_one()
                        assert vc0 == 0
                finally:
                    eng_t.dispose()

                # 5b. 正常打开 Link A（第 1 次亦即末次合法浏览）→ 200，
                # 并在成功计次主响应内有界内联已授权图片与冻结品牌 Logo
                open_a = client.get(f"{_PUBLIC_SHARE_PREFIX}/{tenant_a.code}/{token_a}")
                assert open_a.status_code == 200, open_a.text
                body_a = open_a.json()
                inline_imgs = body_a["inline_images"]
                assert block_img_id in inline_imgs
                assert inline_img_id in inline_imgs
                assert logo1_id in inline_imgs
                # 更换后的新 Logo 未冻结在 v1 快照中，绝不出现在内联图片字典
                assert logo2_id not in inline_imgs
                import base64 as _b64

                assert _b64.b64decode(inline_imgs[block_img_id]["data_base64"]) == _VALID_PNG_BYTES
                assert inline_imgs[block_img_id]["content_type"] == "image/png"
                assert _b64.b64decode(inline_imgs[logo1_id]["data_base64"]) == _VALID_PNG_BYTES

                # 5c. Link A 再次访问耗尽 max_views → 404（绝不返回图片数据）
                open_a_2 = client.get(f"{_PUBLIC_SHARE_PREFIX}/{tenant_a.code}/{token_a}")
                assert open_a_2.status_code == 404
                assert "inline_images" not in open_a_2.json()

                # 5d. 有界内联总容量限制：当图片超过上限时严格截断不超额内联
                from app.modules.analysis import shares_service as _shares_mod

                orig_total_cap = _shares_mod.PUBLIC_SHARE_MAX_INLINE_TOTAL_BYTES
                _shares_mod.PUBLIC_SHARE_MAX_INLINE_TOTAL_BYTES = len(_VALID_PNG_BYTES)
                try:
                    open_b_capped = client.get(f"{_PUBLIC_SHARE_PREFIX}/{tenant_a.code}/{token_b}")
                    assert open_b_capped.status_code == 200, open_b_capped.text
                    capped_imgs = open_b_capped.json()["inline_images"]
                    assert len(capped_imgs) == 1
                    assert sum(item["size_bytes"] for item in capped_imgs.values()) <= len(_VALID_PNG_BYTES)
                finally:
                    _shares_mod.PUBLIC_SHARE_MAX_INLINE_TOTAL_BYTES = orig_total_cap

                # 5e. 撤销 Link B 后立即阻断（404，零图片数据）
                rev_b = client.post(f"{ANALYSIS}/share-links/{link_b_id}/revoke", headers=admin_hdr)
                assert rev_b.status_code == 200, rev_b.text
                after_rev_b = client.get(f"{_PUBLIC_SHARE_PREFIX}/{tenant_a.code}/{token_b}")
                assert after_rev_b.status_code == 404

                # 5f. 租户关闭外链策略（none）后立即阻断（403，零图片数据）
                link_c_r = client.post(
                    f"{ANALYSIS}/share-links",
                    headers=admin_hdr,
                    json={
                        "target_kind": "report_snapshot",
                        "target_id": report_id,
                        "target_version": 1,
                        "expires_at": (current_time[0] + timedelta(hours=24)).isoformat(),
                    },
                )
                assert link_c_r.status_code == 200, link_c_r.text
                token_c = str(link_c_r.json()["share_token"])
                open_c = client.get(f"{_PUBLIC_SHARE_PREFIX}/{tenant_a.code}/{token_c}")
                assert open_c.status_code == 200
                _set_tenant_sharing_modes(client, admin_hdr, "none")
                policy_off_r = client.get(f"{_PUBLIC_SHARE_PREFIX}/{tenant_a.code}/{token_c}")
                assert policy_off_r.status_code == 403

                # 5g. 重新开启策略后篡改快照 evidence_json 中图片 sha256 为空 → Fail-Fast 拒绝 500
                _set_tenant_sharing_modes(client, admin_hdr, "link")
                eng_t2 = create_engine(tenant_a_db_url, poolclass=NullPool)
                try:
                    with eng_t2.begin() as conn:
                        ev_row = conn.execute(
                            sa.select(AnalysisReportSnapshot.evidence_json).where(
                                AnalysisReportSnapshot.report_id == UUID(report_id),
                                AnalysisReportSnapshot.publish_version == 1,
                            )
                        ).scalar_one()
                        tampered = dict(ev_row)
                        tampered["images"] = [
                            {**entry, "sha256": ""} if str(entry.get("file_id")) == block_img_id else entry
                            for entry in tampered.get("images", [])
                        ]
                        conn.execute(
                            sa.update(AnalysisReportSnapshot)
                            .where(
                                AnalysisReportSnapshot.report_id == UUID(report_id),
                                AnalysisReportSnapshot.publish_version == 1,
                            )
                            .values(evidence_json=tampered)
                        )
                finally:
                    eng_t2.dispose()

                sha_missing_r = client.get(f"{_PUBLIC_SHARE_PREFIX}/{tenant_a.code}/{token_c}")
                assert sha_missing_r.status_code == 500, sha_missing_r.text
                assert sha_missing_r.json()["detail"]["reason"] == "snapshot_image_sha256_missing"
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_bl009c_structured_branch_anchor_and_server_authoritative_append_finding(
    platform_admin_url: str,
) -> None:
    """BL-009C：多分支结构化锚点强制接线、不污染 goal、未采纳发现入报告 422、已保存发现入报告与防伪造回归。"""
    enc_key = generate_encryption_key()
    with temporary_platform_database(platform_admin_url) as (_db_name, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        primary_id, _ = asyncio.run(_seed_v7_ai_routes(p_url, enc_key=enc_key))
        settings = Settings(
            platform_database_url=SecretStr(p_url),
            token_signing_key=SecretStr(secrets.token_hex(32)),
            config_encryption_key=SecretStr(enc_key),
            app_env=AppEnv.TEST,
            file_storage_root=TEST_STORAGE_ROOT,
        )
        app = create_app(settings=settings)
        tenant_a = sample.tenants["A"]
        tenant_a_db_url = _tenant_db_url(p_url, tenant_a.database_name)
        try:
            with TestClient(app, base_url="https://testserver") as client:
                admin_tok = _login_tenant(
                    client, username=tenant_a.initial_admin_username, tenant_id=tenant_a.tenant_id
                )
                admin_hdr = _headers(admin_tok)
                admin_emp_id = str(
                    client.get("/api/v1/session/me", headers=admin_hdr).json()["employee"]["employee_id"]
                )

                set_tenant_model_tier_grants(client, admin_hdr, {primary_id: "summary"})
                _set_tenant_model_access_levels(client, admin_hdr, "schema,summary")

                ds_id = _create_sales_dataset(client, admin_hdr, name="多分支自主分析表")
                _grant_dataset_full_policy(client, admin_hdr, dataset_id=ds_id, employee_ids=[admin_emp_id])

                # 构造多分支正式画布：src -> branch_a_filter -> agg_a；以及 src -> branch_b_filter
                cv_r = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=admin_hdr,
                    json={
                        "name": "多分支锚点测试画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {"id": "src", "type": "dataset", "config_version": 1, "config": {"dataset_id": ds_id}},
                                {
                                    "id": "branch_a_filter",
                                    "type": "filter",
                                    "config_version": 1,
                                    "config": {"column": "region", "op": "eq", "value": "华东"},
                                },
                                {
                                    "id": "branch_b_filter",
                                    "type": "filter",
                                    "config_version": 1,
                                    "config": {"column": "region", "op": "eq", "value": "华北"},
                                },
                                {
                                    "id": "agg_a",
                                    "type": "aggregate",
                                    "config_version": 1,
                                    "config": {
                                        "groups": ["brand"],
                                        "measures": [{"op": "sum", "column": "price", "alias": "total_price"}],
                                    },
                                },
                            ],
                            "edges": [
                                {
                                    "id": "ea",
                                    "source": "src",
                                    "source_port": "output",
                                    "target": "branch_a_filter",
                                    "target_port": "main",
                                    "ordinal": 0,
                                },
                                {
                                    "id": "eb",
                                    "source": "src",
                                    "source_port": "output",
                                    "target": "branch_b_filter",
                                    "target_port": "main",
                                    "ordinal": 0,
                                },
                                {
                                    "id": "ea2",
                                    "source": "branch_a_filter",
                                    "source_port": "output",
                                    "target": "agg_a",
                                    "target_port": "main",
                                    "ordinal": 0,
                                },
                            ],
                        },
                        "parameters": [],
                    },
                )
                assert cv_r.status_code == 200, cv_r.text
                canvas_id = str(cv_r.json()["id"])
                formal_before = client.get(f"{ANALYSIS}/canvases/{canvas_id}", headers=admin_hdr).json()["definition"]

                # 模拟模型：故意试图挂到错误的 branch_b_filter（对应代号），校验服务端强绑锚点 branch_a_filter
                def _mock_autonomous_model(
                    _target: ResolvedModelTarget,
                    _timeout: float,
                ) -> tuple[Model, None]:
                    def _respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
                        user_text = ""
                        for msg in messages:
                            for part in msg.parts:
                                if isinstance(part, UserPromptPart) and isinstance(part.content, str):
                                    user_text += part.content
                        parsed_list = json.loads(user_text)
                        ctx_json = parsed_list[0] if isinstance(parsed_list, list) else parsed_list
                        nodes = ctx_json["nodes"]
                        # 选最后一个非锚点节点故意制造漂移
                        wrong_node = nodes[-1]["code"]
                        dim_code = next((c for n in nodes for c in n.get("dimensions", [])), "F1")
                        meas_code = next((c for n in nodes for c in n.get("measures", [])), "F2")
                        tool_name = info.output_tools[0].name if info.output_tools else "final_result"
                        return ModelResponse(
                            parts=[
                                ToolCallPart(
                                    tool_name=tool_name,
                                    args={
                                        "action_kind": "add_summary",
                                        "source_node": wrong_node,
                                        "group_by": [dim_code],
                                        "measure_columns": [meas_code],
                                        "agg_op": "sum",
                                        "rationale": "基于分支做品牌聚合验证",
                                        "proposed_findings": [
                                            {
                                                "category": "fact",
                                                "title": "华东分支品牌汇总表现",
                                                "detail": "已完成该分支按品牌汇总销售额核查。",
                                                "confidence": "high",
                                            }
                                        ],
                                    },
                                    tool_call_id="tc_auto_branch",
                                )
                            ],
                            usage=RequestUsage(input_tokens=120, output_tokens=60),
                        )

                    return FunctionModel(_respond), None

                set_ai_override(app, get_ai_inner_model_builder, _mock_autonomous_model)

                # 1. 启动基于 branch_a_filter 的结构化锚点分支任务
                start_r = client.post(
                    f"{ANALYSIS}/autonomous/tasks",
                    headers=admin_hdr,
                    json={
                        "canvas_id": canvas_id,
                        "goal": "深入分析华东子分支品牌分布",
                        "branch_from_node_id": "branch_a_filter",
                        "branch_from_port": "output",
                        "max_steps": 4,
                    },
                )
                assert start_r.status_code == 200, start_r.text
                task1 = start_r.json()
                task1_id = str(task1["id"])
                assert task1["branch_anchor_node_id"] == "branch_a_filter"
                assert task1["branch_anchor_port"] == "output"
                assert task1["goal"] == "深入分析华东子分支品牌分布"

                # 推进第 1 步：即使模型选了错误节点，新节点必须直接连在 branch_a_filter 下！
                step1_r = client.post(
                    f"{ANALYSIS}/autonomous/tasks/{task1_id}/step",
                    headers=admin_hdr,
                    json={},
                )
                assert step1_r.status_code == 200, step1_r.text
                task1_after = step1_r.json()
                wp1 = task1_after["working_plan_json"]
                orig_ids = {"src", "branch_a_filter", "branch_b_filter", "agg_a"}
                added_nodes = [n for n in wp1["nodes"] if n["id"] not in orig_ids]
                assert len(added_nodes) == 1
                new_node_id = added_nodes[0]["id"]
                incoming_edges = [e for e in wp1["edges"] if e["target"] == new_node_id]
                assert len(incoming_edges) == 1
                assert incoming_edges[0]["source"] == "branch_a_filter"
                assert incoming_edges[0]["source_port"] == "output"
                # 原分支 branch_b_filter 与正式画布完全不动
                assert any(n["id"] == "branch_b_filter" for n in wp1["nodes"])
                formal_after = client.get(f"{ANALYSIS}/canvases/{canvas_id}", headers=admin_hdr).json()["definition"]
                assert formal_after == formal_before

                # 2. 基于未采纳工作副本发现（指向 new_node_id）继续二次分支成功，且首步接入 new_node_id
                assert len(task1_after["findings"]) >= 1
                assert task1_after["findings"][0]["evidence_node_id"] == new_node_id
                start2_r = client.post(
                    f"{ANALYSIS}/autonomous/tasks",
                    headers=admin_hdr,
                    json={
                        "canvas_id": canvas_id,
                        "goal": "继续下钻未采纳工作副本的新聚合节点",
                        "source_task_id": task1_id,
                        "source_finding_index": 0,
                        "branch_from_node_id": new_node_id,
                        "max_steps": 3,
                    },
                )
                assert start2_r.status_code == 200, start2_r.text
                task2 = start2_r.json()
                assert task2["source_task_id"] == task1_id
                assert task2["branch_anchor_node_id"] == new_node_id
                assert any(n["id"] == new_node_id for n in task2["working_plan_json"]["nodes"])

                # 3. 尝试将未采纳工作副本节点发现直接加入分析报告 → 422 finding_working_copy_not_saved！
                append_unapplied = client.post(
                    f"{ANALYSIS}/reports/append-finding",
                    headers=admin_hdr,
                    json={
                        "canvas_id": canvas_id,
                        "source_task_id": task1_id,
                        "finding_index": 0,
                        "new_report_title": "试图塞入未保存节点",
                    },
                )
                assert append_unapplied.status_code == 422, append_unapplied.text
                assert append_unapplied.json()["detail"]["reason"] == "finding_working_copy_not_saved"

                # 4. 在任务 1 写入一条锚定正式画布 agg_a 的已核验发现与一条无依据事实发现，测试权威核验与防伪造
                base_calc_ev = task1_after["findings"][0].get("calculation_evidence")
                agg_calc_ev = (
                    {**base_calc_ev, "node_id": "agg_a", "port": "output"} if isinstance(base_calc_ev, dict) else None
                )
                eng_t = create_engine(tenant_a_db_url, poolclass=NullPool)
                try:
                    with eng_t.begin() as conn:
                        existing_findings = list(
                            conn.execute(
                                sa.select(AnalysisAutonomousTask.findings_json).where(
                                    AnalysisAutonomousTask.id == UUID(task1_id)
                                )
                            ).scalar_one()
                            or []
                        )
                        existing_findings.append(
                            {
                                "title": "华东正式分支销售额表现",
                                "detail": "正式画布 agg_a 聚合显示华东区域各品牌销售额已完成统计。",
                                "category": "fact",
                                "confidence": "high",
                                "evidence_node_id": "agg_a",
                                "evidence_port": "output",
                                "calculation_evidence": agg_calc_ev,
                            }
                        )
                        existing_findings.append(
                            {
                                "title": "无依据数值臆测",
                                "detail": "预计营收将飙升 999 万",
                                "category": "fact",
                                "confidence": "low",
                                "evidence_node_id": None,
                                "evidence_port": None,
                            }
                        )
                        conn.execute(
                            sa.update(AnalysisAutonomousTask)
                            .where(AnalysisAutonomousTask.id == UUID(task1_id))
                            .values(findings_json=existing_findings)
                        )
                finally:
                    eng_t.dispose()

                saved_finding_idx = len(task1_after["findings"])
                unbound_finding_idx = saved_finding_idx + 1

                # 无依据事实发现 → 422 ai_conclusion_missing_evidence_binding
                append_unbound = client.post(
                    f"{ANALYSIS}/reports/append-finding",
                    headers=admin_hdr,
                    json={
                        "canvas_id": canvas_id,
                        "source_task_id": task1_id,
                        "finding_index": unbound_finding_idx,
                    },
                )
                assert append_unbound.status_code == 422, append_unbound.text
                assert append_unbound.json()["detail"]["reason"] == "ai_conclusion_missing_evidence_binding"

                # 已保存正式画布节点发现 → 成功新建报告草稿，再追加到同一报告
                append_new = client.post(
                    f"{ANALYSIS}/reports/append-finding",
                    headers=admin_hdr,
                    json={
                        "canvas_id": canvas_id,
                        "source_task_id": task1_id,
                        "finding_index": saved_finding_idx,
                        "new_report_title": "洞察权威落地报告",
                    },
                )
                assert append_new.status_code == 200, append_new.text
                rep_id = str(append_new.json()["report_id"])
                assert append_new.json()["created_new"] is True
                rep_detail = client.get(f"{ANALYSIS}/reports/{rep_id}", headers=admin_hdr).json()
                assert rep_detail["blocks"][0]["canvas_id"] == canvas_id
                assert rep_detail["blocks"][0]["node_id"] == "agg_a"
                assert "华东正式分支销售额表现" in rep_detail["blocks"][0]["title"]

                append_existing = client.post(
                    f"{ANALYSIS}/reports/append-finding",
                    headers=admin_hdr,
                    json={
                        "canvas_id": canvas_id,
                        "source_task_id": task1_id,
                        "finding_index": saved_finding_idx,
                        "target_report_id": rep_id,
                        "expected_version": 1,
                    },
                )
                assert append_existing.status_code == 200, append_existing.text
                assert append_existing.json()["created_new"] is False
                assert append_existing.json()["report_version"] == 2

                # 正式画布升版后，旧任务发现再次追加 → 409 finding_canvas_version_stale
                bump_cv = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=admin_hdr,
                    json={
                        "id": canvas_id,
                        "version": 1,
                        "name": "多分支锚点测试画布v2",
                        "definition": formal_before,
                        "parameters": [],
                    },
                )
                assert bump_cv.status_code == 200, bump_cv.text
                append_stale = client.post(
                    f"{ANALYSIS}/reports/append-finding",
                    headers=admin_hdr,
                    json={
                        "canvas_id": canvas_id,
                        "source_task_id": task1_id,
                        "finding_index": saved_finding_idx,
                    },
                )
                assert append_stale.status_code == 409, append_stale.text
                assert append_stale.json()["detail"]["reason"] == "finding_canvas_version_stale"
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_bl028_ai_dashboard_propose_and_bl029_multivalue_linkage(
    platform_admin_url: str,
) -> None:
    """BL-028 & BL-029：v7 核准模型仪表盘提案零泄露/零自动保存/撤权复核/拦截，及多值联动筛选与 can_interact 边界。"""
    enc_key = generate_encryption_key()
    with temporary_platform_database(platform_admin_url) as (_db_name, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        primary_id, _ = asyncio.run(_seed_v7_ai_routes(p_url, enc_key=enc_key))
        settings = Settings(
            platform_database_url=SecretStr(p_url),
            token_signing_key=SecretStr(secrets.token_hex(32)),
            config_encryption_key=SecretStr(enc_key),
            app_env=AppEnv.TEST,
            file_storage_root=TEST_STORAGE_ROOT,
        )
        app = create_app(settings=settings)
        tenant_a = sample.tenants["A"]
        tenant_a_db_url = _tenant_db_url(p_url, tenant_a.database_name)
        tenant_a_dept_id = next(iter(tenant_a.departments.values()))
        try:
            with TestClient(app, base_url="https://testserver") as client:
                admin_tok = _login_tenant(
                    client, username=tenant_a.initial_admin_username, tenant_id=tenant_a.tenant_id
                )
                admin_hdr = _headers(admin_tok)
                admin_emp_id = str(
                    client.get("/api/v1/session/me", headers=admin_hdr).json()["employee"]["employee_id"]
                )

                viewer_acct = sample.accounts["李华"]
                viewer_emp_id = viewer_acct.employee_ids_by_tenant["A"]
                _grant_tenant_role(
                    tenant_a_db_url,
                    employee_id=viewer_emp_id,
                    department_id=tenant_a_dept_id,
                    permission_codes=[ANALYSIS_CANVAS_READ, ANALYSIS_CANVAS_EXECUTE, ANALYSIS_DATASET_READ],
                )
                viewer_tok = _login_tenant(client, username=viewer_acct.username, tenant_id=tenant_a.tenant_id)
                viewer_hdr = _headers(viewer_tok)

                set_tenant_model_tier_grants(client, admin_hdr, {primary_id: "summary"})
                _set_tenant_model_access_levels(client, admin_hdr, "schema,summary")

                ds_id = _create_sales_dataset(client, admin_hdr, name="绝密区域经营台账表XYZ")
                pol_ver = _grant_dataset_full_policy(
                    client,
                    admin_hdr,
                    dataset_id=ds_id,
                    employee_ids=[admin_emp_id, str(viewer_emp_id)],
                    model_access_level="summary",
                )
                c1_id = _create_agg_canvas(client, admin_hdr, name="绝密核心营收画布Alpha", dataset_id=ds_id)
                c2_id = _create_agg_canvas(client, admin_hdr, name="绝密区域对比画布Beta", dataset_id=ds_id)

                captured_prompts: list[str] = []
                bump_during_call = [False]

                def _mock_propose_model(
                    _target: ResolvedModelTarget,
                    _timeout: float,
                ) -> tuple[Model, None]:
                    def _respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
                        full_text = ""
                        for msg in messages:
                            for part in msg.parts:
                                if isinstance(part, UserPromptPart) and isinstance(part.content, str):
                                    full_text += part.content
                        captured_prompts.append(full_text)

                        if bump_during_call[0]:
                            # 模拟模型等待期间正式画布版本被修改，触发后置复核拦截
                            eng_tmp = create_engine(tenant_a_db_url, poolclass=NullPool)
                            try:
                                with eng_tmp.begin() as conn:
                                    conn.execute(
                                        sa.text("UPDATE analysis_canvases SET version = version + 1 WHERE id = :cid"),
                                        {"cid": UUID(c1_id)},
                                    )
                            finally:
                                eng_tmp.dispose()

                        # 严格使用输入白名单代号输出两个组件提案
                        parsed_list = json.loads(full_text)
                        ctx_json = parsed_list[0] if isinstance(parsed_list, list) else parsed_list
                        c1 = ctx_json["canvases"][0]
                        c2 = ctx_json["canvases"][1]
                        n1 = c1["nodes"][-1]
                        n2 = c2["nodes"][-1]
                        dim1 = n1["dimensions"][0]
                        meas1 = n1["measures"][0]
                        dim2 = n2["dimensions"][0]
                        meas2 = n2["measures"][0]
                        shared_k = [dim1["shared_key_code"]] if dim1.get("shared_key_code") else []
                        tool_name = info.output_tools[0].name if info.output_tools else "final_result"
                        return ModelResponse(
                            parts=[
                                ToolCallPart(
                                    tool_name=tool_name,
                                    args={
                                        "suggested_title_theme": "经营总览驾驶舱",
                                        "rationale": "将两张汇总视图并排展示并按公共维度代号开启联动筛选。",
                                        "widgets": [
                                            {
                                                "canvas_code": c1["code"],
                                                "node_code": n1["code"],
                                                "visual_type": "bar",
                                                "title_hint": "核心分布柱状图",
                                                "x_field_code": dim1["code"],
                                                "measure_codes": [meas1["code"]],
                                                "linkage_key_codes": shared_k,
                                                "width_span": 6,
                                                "height_rows": 4,
                                                "reason": "主汇总视图适合横向对比",
                                            },
                                            {
                                                "canvas_code": c2["code"],
                                                "node_code": n2["code"],
                                                "visual_type": "table",
                                                "title_hint": "明细对照表",
                                                "x_field_code": dim2["code"],
                                                "measure_codes": [meas2["code"]],
                                                "linkage_key_codes": shared_k,
                                                "width_span": 6,
                                                "height_rows": 4,
                                                "reason": "便于核对精确数值",
                                            },
                                        ],
                                        "global_filters": [],
                                    },
                                    tool_call_id="tc_dash_propose",
                                )
                            ],
                            usage=RequestUsage(input_tokens=200, output_tokens=110),
                        )

                    return FunctionModel(_respond), None

                set_ai_override(app, get_ai_inner_model_builder, _mock_propose_model)

                # 1. 成功生成 AI 仪表盘提案：外发零真实名称与数据行、auto_saved=False、不建库表记录
                prop_r = client.post(
                    f"{ANALYSIS}/dashboards/propose",
                    headers=admin_hdr,
                    json={"canvas_ids": [c1_id, c2_id], "focus_style": "executive_overview", "max_widgets": 6},
                )
                assert prop_r.status_code == 200, prop_r.text
                prop = prop_r.json()
                assert prop["auto_saved"] is False
                assert prop["model_name"] == "deepseek-chat"
                assert prop["provider_code"] == "deepseek"
                assert len(prop["layout"]["widgets"]) == 2
                assert {w["canvas_id"] for w in prop["layout"]["widgets"]} == {c1_id, c2_id}
                assert prop["input_tokens"] > 0

                assert len(captured_prompts) == 1
                outbound = captured_prompts[0]
                for forbidden in (
                    "绝密区域经营台账表XYZ",
                    "绝密核心营收画布Alpha",
                    "绝密区域对比画布Beta",
                    "region",
                    "price",
                    "华为",
                    "华东",
                ):
                    assert forbidden not in outbound, f"外发给模型的提示词泄露敏感信息：{forbidden}"
                assert "C1" in outbound
                assert "C2" in outbound

                # 零自动落库确认
                eng_t = create_engine(tenant_a_db_url, poolclass=NullPool)
                try:
                    with eng_t.connect() as conn:
                        cnt = conn.execute(sa.select(sa.func.count()).select_from(AnalysisDashboard)).scalar_one()
                        assert cnt == 0
                finally:
                    eng_t.dispose()

                # 2. 调用期间画布版本变更触发后置复核拦截（409）
                bump_during_call[0] = True
                stale_prop = client.post(
                    f"{ANALYSIS}/dashboards/propose",
                    headers=admin_hdr,
                    json={"canvas_ids": [c1_id, c2_id]},
                )
                assert stale_prop.status_code in {403, 409}, stale_prop.text
                bump_during_call[0] = False

                # 3. 数据集 model_access_level=none 预检阻断（0 外发并写入 dashboard_propose 审计记录）
                pol_ver = _grant_dataset_full_policy(
                    client,
                    admin_hdr,
                    dataset_id=ds_id,
                    employee_ids=[admin_emp_id, str(viewer_emp_id)],
                    model_access_level="none",
                    version=pol_ver,
                )
                before_calls = len(captured_prompts)
                blocked_r = client.post(
                    f"{ANALYSIS}/dashboards/propose",
                    headers=admin_hdr,
                    json={"canvas_ids": [c1_id]},
                )
                assert blocked_r.status_code == 403, blocked_r.text
                assert len(captured_prompts) == before_calls

                eng_t2 = create_engine(tenant_a_db_url, poolclass=NullPool)
                try:
                    with eng_t2.connect() as conn:
                        rec = conn.execute(
                            sa.select(AnalysisModelAccessRecord)
                            .where(
                                AnalysisModelAccessRecord.access_scope == "dashboard_propose",
                                AnalysisModelAccessRecord.dispatched_to_provider.is_(False),
                            )
                            .limit(1)
                        ).scalar_one_or_none()
                        assert rec is not None
                finally:
                    eng_t2.dispose()

                # 4. BL-029：显式保存看板并验证多值 linkage_filters 精准筛选与 can_interact=False 403
                create_dash = client.post(
                    f"{ANALYSIS}/dashboards",
                    headers=admin_hdr,
                    json={
                        "name": "多值联动验证看板",
                        "layout": {
                            "columns": 12,
                            "widgets": [
                                {
                                    "widget_id": "w1",
                                    "title": "区域一",
                                    "widget_type": "chart",
                                    "canvas_id": c1_id,
                                    "node_id": "agg",
                                    "port": "output",
                                    "position": {"x": 0, "y": 0, "w": 6, "h": 4},
                                    "linkage_keys": ["region"],
                                },
                                {
                                    "widget_id": "w2",
                                    "title": "区域二",
                                    "widget_type": "table",
                                    "canvas_id": c2_id,
                                    "node_id": "agg",
                                    "port": "output",
                                    "position": {"x": 6, "y": 0, "w": 6, "h": 4},
                                    "linkage_keys": ["region"],
                                },
                            ],
                        },
                        "global_filters": [],
                    },
                )
                assert create_dash.status_code == 200, create_dash.text
                dash_id = str(create_dash.json()["id"])

                q_multi = client.post(
                    f"{ANALYSIS}/dashboards/{dash_id}/query",
                    headers=admin_hdr,
                    json={
                        "filter_values": {},
                        "linkage_filters": {"region": ["华东", "华北"]},
                        "source_widget_id": "w1",
                    },
                )
                assert q_multi.status_code == 200, q_multi.text
                w2_res = next(w for w in q_multi.json()["widgets"] if w["widget_id"] == "w2")
                assert w2_res["status"] == "ok"
                regions_returned = {row["region"] for row in w2_res["rows"]}
                assert regions_returned == {"华东", "华北"}

                # 分享看板给 viewer 但关闭 can_interact → 传 linkage_filters 返回 403
                _replace_internal_shares(
                    client,
                    admin_hdr,
                    asset_type="dashboard",
                    asset_id=dash_id,
                    items=[
                        {
                            "grantee_type": "employee",
                            "grantee_id": str(viewer_emp_id),
                            "can_view": True,
                            "can_run": True,
                            "can_interact": False,
                        }
                    ],
                )
                for cid in (c1_id, c2_id):
                    _replace_internal_shares(
                        client,
                        admin_hdr,
                        asset_type="canvas",
                        asset_id=cid,
                        items=[
                            {
                                "grantee_type": "employee",
                                "grantee_id": str(viewer_emp_id),
                                "can_view": True,
                                "can_run": True,
                            }
                        ],
                    )
                deny_interact = client.post(
                    f"{ANALYSIS}/dashboards/{dash_id}/query",
                    headers=viewer_hdr,
                    json={"filter_values": {}, "linkage_filters": {"region": ["华东"]}},
                )
                assert deny_interact.status_code == 403, deny_interact.text
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_bl031_templates_brand_auto_report_and_bl032a_workspace_overview(
    platform_admin_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """BL-031 & BL-032A：模板防扩权脱敏、克隆清理、自动报告审批建报撤权及工作台概览批量授权回归。"""
    enc_key = generate_encryption_key()
    with temporary_platform_database(platform_admin_url) as (_db_name, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        settings = Settings(
            platform_database_url=SecretStr(p_url),
            token_signing_key=SecretStr(secrets.token_hex(32)),
            config_encryption_key=SecretStr(enc_key),
            app_env=AppEnv.TEST,
            file_storage_root=TEST_STORAGE_ROOT,
        )
        app = create_app(settings=settings)
        tenant_a = sample.tenants["A"]
        tenant_a_db_url = _tenant_db_url(p_url, tenant_a.database_name)
        tenant_a_dept_id = next(iter(tenant_a.departments.values()))
        try:
            with TestClient(app, base_url="https://testserver") as client:
                admin_tok = _login_tenant(
                    client, username=tenant_a.initial_admin_username, tenant_id=tenant_a.tenant_id
                )
                admin_hdr = _headers(admin_tok)
                admin_emp_id = str(
                    client.get("/api/v1/session/me", headers=admin_hdr).json()["employee"]["employee_id"]
                )

                # 准备员工 B（含 MANAGE 但对特定报告仅只读分享，测试防扩权与撤权）
                staff_acct = sample.accounts["李华"]
                staff_emp_id = staff_acct.employee_ids_by_tenant["A"]
                _grant_tenant_role(
                    tenant_a_db_url,
                    employee_id=staff_emp_id,
                    department_id=tenant_a_dept_id,
                    permission_codes=[
                        ANALYSIS_CANVAS_READ,
                        ANALYSIS_CANVAS_MANAGE,
                        ANALYSIS_CANVAS_EXECUTE,
                        ANALYSIS_DATASET_READ,
                    ],
                )
                staff_tok = _login_tenant(client, username=staff_acct.username, tenant_id=tenant_a.tenant_id)
                staff_hdr = _headers(staff_tok)

                proj_r = client.post(
                    f"{ANALYSIS}/projects",
                    headers=admin_hdr,
                    json={"name": "第8批工作台与模板项目"},
                )
                assert proj_r.status_code == 200, proj_r.text
                proj_id = str(proj_r.json()["id"])

                ds_id = _create_sales_dataset(client, admin_hdr, name="模板与概览销售表")
                pol_ver = _grant_dataset_full_policy(
                    client,
                    admin_hdr,
                    dataset_id=ds_id,
                    employee_ids=[admin_emp_id, str(staff_emp_id)],
                )
                canvas_id = _create_agg_canvas(client, admin_hdr, name="模板关联画布", dataset_id=ds_id)

                # 1. 上传私有图，创建包含私有图与数值 AI 结论的报告
                up_priv = client.post(
                    f"{ANALYSIS}/reports/images",
                    headers=admin_hdr,
                    files={"file": ("private.png", _VALID_PNG_BYTES, "image/png")},
                )
                assert up_priv.status_code == 200
                priv_img_id = str(up_priv.json()["file_id"])

                rep_r = client.post(
                    f"{ANALYSIS}/reports",
                    headers=admin_hdr,
                    json={
                        "title": "含机密结论原报告",
                        "mode": "static",
                        "blocks": [
                            {
                                "block_id": "img1",
                                "block_type": "image",
                                "title": "私有截图",
                                "image_file_id": priv_img_id,
                            },
                            {
                                "block_id": "ai1",
                                "block_type": "ai_conclusion",
                                "title": "关键数值",
                                "content": "华东区域总营收达到 1280000 元",
                                "canvas_id": canvas_id,
                                "node_id": "agg",
                                "port": "output",
                                "conclusion_category": "fact",
                                "evidence_note": "机密运行号 run-998",
                            },
                            {
                                "block_id": "tbl1",
                                "block_type": "canvas_table",
                                "title": "区域表",
                                "canvas_id": canvas_id,
                                "node_id": "agg",
                                "port": "output",
                            },
                        ],
                    },
                )
                assert rep_r.status_code == 200, rep_r.text
                src_report_id = str(rep_r.json()["id"])

                # 给员工 B 仅分享只读（无 can_edit / can_reshare）→ 另存为模板必须 403！
                # 将原报告绑定项目且员工 B 仅持有项目 viewer 角色，验证即使拥有全局 MANAGE 也严禁绕过项目与再分享边界
                proj_mem_r = client.put(
                    f"{ANALYSIS}/projects/{proj_id}/members",
                    headers=admin_hdr,
                    json={
                        "version": 1,
                        "members": [
                            {"grantee_type": "employee", "grantee_id": admin_emp_id, "role": "owner"},
                            {"grantee_type": "employee", "grantee_id": str(staff_emp_id), "role": "viewer"},
                        ],
                    },
                )
                assert proj_mem_r.status_code == 200, proj_mem_r.text

                proj_rep_r = client.post(
                    f"{ANALYSIS}/reports",
                    headers=admin_hdr,
                    json={
                        "project_id": proj_id,
                        "title": "项目内只读防扩权原报告",
                        "mode": "static",
                        "blocks": [
                            {
                                "block_id": "tbl1",
                                "block_type": "canvas_table",
                                "title": "区域表",
                                "canvas_id": canvas_id,
                                "node_id": "agg",
                                "port": "output",
                            },
                        ],
                    },
                )
                assert proj_rep_r.status_code == 200, proj_rep_r.text
                proj_report_id = str(proj_rep_r.json()["id"])

                _replace_internal_shares(
                    client,
                    admin_hdr,
                    asset_type="report",
                    asset_id=src_report_id,
                    items=[
                        {
                            "grantee_type": "employee",
                            "grantee_id": str(staff_emp_id),
                            "can_view": True,
                            "can_run": True,
                            "can_edit": False,
                            "can_reshare": False,
                        }
                    ],
                )
                _replace_internal_shares(
                    client,
                    admin_hdr,
                    asset_type="canvas",
                    asset_id=canvas_id,
                    items=[
                        {
                            "grantee_type": "employee",
                            "grantee_id": str(staff_emp_id),
                            "can_view": True,
                            "can_run": True,
                        }
                    ],
                )
                deny_save_tpl = client.post(
                    f"{ANALYSIS}/reports/{proj_report_id}/save-as-template",
                    headers=staff_hdr,
                    json={"name": "越权另存模板"},
                )
                assert deny_save_tpl.status_code == 403, deny_save_tpl.text

                # 拥有者另存为模板成功，且私有图片、1280000 数值正文与 evidence_note 全部剥离
                save_tpl = client.post(
                    f"{ANALYSIS}/reports/{src_report_id}/save-as-template",
                    headers=admin_hdr,
                    json={"name": "脱敏周报结构模板"},
                )
                assert save_tpl.status_code == 200, save_tpl.text
                sanitized_tpl_id = str(save_tpl.json()["id"])
                sanitized_tpl = client.get(f"{ANALYSIS}/report-templates/{sanitized_tpl_id}", headers=admin_hdr).json()
                assert all(b["block_type"] != "image" for b in sanitized_tpl["blocks"])
                ai_blk = next(b for b in sanitized_tpl["blocks"] if b["block_type"] == "ai_conclusion")
                assert "1280000" not in (ai_blk.get("content") or "")
                assert ai_blk.get("evidence_note") is None
                assert ai_blk["canvas_id"] == canvas_id

                # 2. 新建带模板自有图片的模板，测试模板图片下载、克隆新建报告及失败磁盘清理
                up_tpl_img = client.post(
                    f"{ANALYSIS}/reports/images",
                    headers=admin_hdr,
                    files={"file": ("tpl_banner.png", _VALID_PNG_2_BYTES, "image/png")},
                )
                assert up_tpl_img.status_code == 200
                tpl_img_id = str(up_tpl_img.json()["file_id"])

                tpl_r = client.post(
                    f"{ANALYSIS}/report-templates",
                    headers=admin_hdr,
                    json={
                        "name": "带自有配图周报模板",
                        "mode": "static",
                        "blocks": [
                            {
                                "block_id": "img1",
                                "block_type": "image",
                                "title": "模板封面图",
                                "image_file_id": tpl_img_id,
                            },
                            {
                                "block_id": "tbl1",
                                "block_type": "canvas_table",
                                "title": "区域汇总",
                                "canvas_id": canvas_id,
                                "node_id": "agg",
                                "port": "output",
                            },
                        ],
                    },
                )
                assert tpl_r.status_code == 200, tpl_r.text
                tpl_id = str(tpl_r.json()["id"])

                # 员工 B 有画布与数据集授权 → 列表可见、可下载模板图
                staff_tpl_items = client.get(f"{ANALYSIS}/report-templates", headers=staff_hdr).json()["items"]
                assert any(t["id"] == tpl_id for t in staff_tpl_items)
                tpl_img_dl = client.get(f"{ANALYSIS}/report-templates/{tpl_id}/images/{tpl_img_id}", headers=staff_hdr)
                assert tpl_img_dl.status_code == 200
                assert tpl_img_dl.content == _VALID_PNG_2_BYTES

                # 基于模板新建报告 → 克隆出独立图片文件 ID
                from_tpl_r = client.post(
                    f"{ANALYSIS}/report-templates/{tpl_id}/create-report",
                    headers=admin_hdr,
                    json={"title": "由模板生成的报告"},
                )
                assert from_tpl_r.status_code == 200, from_tpl_r.text
                cloned_rep_id = str(from_tpl_r.json()["id"])
                cloned_rep = client.get(f"{ANALYSIS}/reports/{cloned_rep_id}", headers=admin_hdr).json()
                cloned_img_id = cloned_rep["blocks"][0]["image_file_id"]
                assert cloned_img_id != tpl_img_id

                # 模拟事务提交前审计写入失败 → 验证磁盘不残留孤儿物理文件
                tenant_files_dir = TEST_STORAGE_ROOT / "tenants" / str(tenant_a.tenant_id)
                before_files = {p for p in tenant_files_dir.rglob("*") if p.is_file()}

                async def _boom_audit(*_args: object, **_kwargs: object) -> None:
                    raise RuntimeError("模拟模板建报提交前故障")

                with monkeypatch.context() as mp:
                    mp.setattr(report_templates_service, "write_tenant_audit", _boom_audit)
                    fail_r = client.post(
                        f"{ANALYSIS}/report-templates/{tpl_id}/create-report",
                        headers=admin_hdr,
                        json={"title": "失败回滚测试报告"},
                    )
                    assert fail_r.status_code == 500
                after_files = {p for p in tenant_files_dir.rglob("*") if p.is_file()}
                assert after_files == before_files, f"事务失败后残留物理文件：{after_files - before_files}"

                # 3. 品牌单例首次写入并发安全验证（表为空时两个 version=1 并发，必为一 200 一 409，绝不 500）
                barrier = threading.Barrier(2)

                def _concurrent_brand_put(title: str) -> int:
                    barrier.wait(timeout=5.0)
                    r = client.put(
                        f"{ANALYSIS}/reports/brand-settings",
                        headers=admin_hdr,
                        json={
                            "header_title": title,
                            "accent_color": "#0F766E",
                            "header_bg_color": "#F0FDFA",
                            "theme_preset": "executive",
                            "version": 1,
                        },
                    )
                    return r.status_code

                with ThreadPoolExecutor(max_workers=2) as pool:
                    fut_a = pool.submit(_concurrent_brand_put, "自动定期品牌周报")
                    fut_b = pool.submit(_concurrent_brand_put, "并发写入品牌周报")
                    statuses = sorted([fut_a.result(), fut_b.result()])
                assert statuses == [200, 409], f"品牌单例首次并发写入预期 [200, 409]，实际 {statuses}"

                # 统一将品牌页眉更新为明确值供后续自动报告草稿断言
                cur_brand = client.get(f"{ANALYSIS}/reports/brand-settings", headers=admin_hdr).json()
                brand_put = client.put(
                    f"{ANALYSIS}/reports/brand-settings",
                    headers=admin_hdr,
                    json={
                        "header_title": "自动定期品牌周报",
                        "accent_color": "#0F766E",
                        "header_bg_color": "#F0FDFA",
                        "theme_preset": "executive",
                        "version": cur_brand["version"],
                    },
                )
                assert brand_put.status_code == 200, brand_put.text

                # 模板绑定 auto_report 调度 → 触发 pending_review → 审批原子新建报告与 v1 快照

                sched_r = client.post(
                    f"{ANALYSIS}/schedules",
                    headers=admin_hdr,
                    json={
                        "name": "每周模板自动报告",
                        "target_kind": "auto_report",
                        "report_template_id": tpl_id,
                        "trigger_kind": "cron",
                        "cron_expr": "0 9 * * 1",
                        "timezone": "Asia/Shanghai",
                    },
                )
                assert sched_r.status_code == 200, sched_r.text
                sched_id = str(sched_r.json()["id"])

                # 被调度绑定的模板禁止删除（409）
                del_in_use = client.delete(f"{ANALYSIS}/report-templates/{tpl_id}", headers=admin_hdr)
                assert del_in_use.status_code == 409, del_in_use.text

                trig_r = client.post(f"{ANALYSIS}/schedules/{sched_id}/trigger", headers=admin_hdr, json={})
                assert trig_r.status_code == 200, trig_r.text
                run_data = trig_r.json()
                run_id = str(run_data["id"])
                assert run_data["status"] == "pending_review"

                draft_r = client.get(f"{ANALYSIS}/schedules/{sched_id}/runs/{run_id}/draft", headers=admin_hdr)
                assert draft_r.status_code == 200, draft_r.text
                draft_snap = draft_r.json()["draft_report_snapshot"]
                assert draft_snap["brand_style"]["header_title"] == "自动定期品牌周报"
                assert draft_snap["report_template_id"] == tpl_id

                approve_r = client.post(
                    f"{ANALYSIS}/schedules/{sched_id}/runs/{run_id}/review",
                    headers=admin_hdr,
                    json={"action": "approve", "review_note": "复核无误批准发布"},
                )
                assert approve_r.status_code == 200, approve_r.text
                approved_run = approve_r.json()
                assert approved_run["status"] == "published"
                published_report_id = approved_run["result_summary"].get("report_id")
                assert published_report_id is not None
                assert approved_run["published_snapshot_version"] == 1

                # 校验新报告的 v1 不可变快照与克隆后图片均可正常读取
                new_snap = client.get(f"{ANALYSIS}/reports/{published_report_id}/snapshots/1", headers=admin_hdr)
                assert new_snap.status_code == 200, new_snap.text
                new_snap_img_id = new_snap.json()["frozen_blocks"][0]["image_file_id"]
                assert new_snap_img_id != tpl_img_id
                new_snap_img_dl = client.get(
                    f"{ANALYSIS}/reports/{published_report_id}/images/{new_snap_img_id}?publish_version=1",
                    headers=admin_hdr,
                )
                assert new_snap_img_dl.status_code == 200
                assert new_snap_img_dl.content == _VALID_PNG_2_BYTES

                # 4. BL-032A：工作台概览正向非空 + 损坏数据隔离 + 撤权实时隐藏与计数一致
                # 先往数据库注入一条损坏字段定义的持久化数据集，验证概览只隔离损坏项而不清空有效数据集
                eng_t = create_engine(tenant_a_db_url, poolclass=NullPool)
                try:
                    with eng_t.begin() as conn:
                        conn.execute(
                            sa.text(
                                "INSERT INTO analysis_datasets "
                                "(id, name, owner_employee_id, definition, version) "
                                "VALUES (:id, '损坏数据集', :emp, CAST(:def_json AS jsonb), 1)"
                            ),
                            {
                                "id": uuid4(),
                                "emp": UUID(admin_emp_id),
                                "def_json": '{"kind": "file", "broken_not_valid": true}',
                            },
                        )
                finally:
                    eng_t.dispose()

                ov_admin = client.get(f"{ANALYSIS}/workspace/overview", headers=admin_hdr)
                assert ov_admin.status_code == 200, ov_admin.text
                ov_data = ov_admin.json()
                assert ov_data["summary_counts"]["canvas_count"] >= 1
                assert ov_data["summary_counts"]["project_count"] >= 1
                assert ov_data["summary_counts"]["dataset_count"] >= 1
                assert ov_data["summary_counts"]["report_count"] >= 3
                assert any(c["id"] == canvas_id for c in ov_data["recent_canvases"])
                assert any(p["id"] == proj_id for p in ov_data["projects"])
                ds_item = next(d for d in ov_data["recent_data_updates"] if d["dataset_id"] == ds_id)
                assert ds_item["updated_at"] is not None

                # 准备员工 C（仅 READ，无 MANAGE，用于验证独立报告分享与撤权计数归零）
                reader_acct = sample.accounts["赵磊"]
                reader_emp_id = reader_acct.employee_ids_by_tenant["A"]
                _grant_tenant_role(
                    tenant_a_db_url,
                    employee_id=reader_emp_id,
                    department_id=tenant_a_dept_id,
                    permission_codes=[ANALYSIS_CANVAS_READ, ANALYSIS_DATASET_READ],
                )
                reader_tok = _login_tenant(client, username=reader_acct.username, tenant_id=tenant_a.tenant_id)
                reader_hdr = _headers(reader_tok)

                # 员工 B 撤权前在工作台与模板均可见；员工 C 获分享后可见 1 份报告
                _replace_internal_shares(
                    client,
                    admin_hdr,
                    asset_type="report",
                    asset_id=src_report_id,
                    items=[
                        {
                            "grantee_type": "employee",
                            "grantee_id": str(staff_emp_id),
                            "can_view": True,
                            "can_run": True,
                        },
                        {
                            "grantee_type": "employee",
                            "grantee_id": str(reader_emp_id),
                            "can_view": True,
                        },
                    ],
                )
                ov_staff_before = client.get(f"{ANALYSIS}/workspace/overview", headers=staff_hdr).json()
                assert ov_staff_before["summary_counts"]["canvas_count"] >= 1
                assert ov_staff_before["summary_counts"]["project_count"] >= 1
                assert ov_staff_before["summary_counts"]["dataset_count"] >= 1
                assert any(r["id"] == proj_report_id for r in ov_staff_before["recent_reports"])

                ov_reader_before = client.get(f"{ANALYSIS}/workspace/overview", headers=reader_hdr).json()
                assert ov_reader_before["summary_counts"]["report_count"] == 1
                assert [r["id"] for r in ov_reader_before["recent_reports"]] == [src_report_id]

                # 撤销员工 B 数据集策略、项目成员身份与画布/报告分享，以及员工 C 的报告分享
                _grant_dataset_full_policy(
                    client, admin_hdr, dataset_id=ds_id, employee_ids=[admin_emp_id], version=pol_ver
                )
                proj_rev_r = client.put(
                    f"{ANALYSIS}/projects/{proj_id}/members",
                    headers=admin_hdr,
                    json={
                        "version": 2,
                        "members": [
                            {"grantee_type": "employee", "grantee_id": admin_emp_id, "role": "owner"},
                        ],
                    },
                )
                assert proj_rev_r.status_code == 200, proj_rev_r.text
                _replace_internal_shares(client, admin_hdr, asset_type="canvas", asset_id=canvas_id, items=[])
                _replace_internal_shares(client, admin_hdr, asset_type="report", asset_id=src_report_id, items=[])

                # 模板撤权一致性验证（列表、详情、图片、基于模板新建全部立即隐藏/404）
                tpl_list_after = client.get(f"{ANALYSIS}/report-templates", headers=staff_hdr).json()["items"]
                assert all(t["id"] != tpl_id for t in tpl_list_after)
                assert client.get(f"{ANALYSIS}/report-templates/{tpl_id}", headers=staff_hdr).status_code == 404
                revoked_tpl_img = client.get(
                    f"{ANALYSIS}/report-templates/{tpl_id}/images/{tpl_img_id}", headers=staff_hdr
                )
                assert revoked_tpl_img.status_code == 404
                assert (
                    client.post(
                        f"{ANALYSIS}/report-templates/{tpl_id}/create-report",
                        headers=staff_hdr,
                        json={"title": "撤权后新建"},
                    ).status_code
                    == 404
                )

                # 工作台概览撤权后：员工 B 失去画布、数据集、项目及项目内报告；员工 C 独立报告归零
                ov_staff_after = client.get(f"{ANALYSIS}/workspace/overview", headers=staff_hdr).json()
                assert ov_staff_after["summary_counts"]["canvas_count"] == 0
                assert ov_staff_after["summary_counts"]["project_count"] == 0
                assert ov_staff_after["summary_counts"]["dataset_count"] == 0
                assert ov_staff_after["recent_canvases"] == []
                assert ov_staff_after["projects"] == []
                assert ov_staff_after["recent_data_updates"] == []
                assert all(r["id"] != proj_report_id for r in ov_staff_after["recent_reports"])

                ov_reader_after = client.get(f"{ANALYSIS}/workspace/overview", headers=reader_hdr).json()
                assert ov_reader_after["summary_counts"]["report_count"] == 0
                assert ov_reader_after["recent_reports"] == []
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))
