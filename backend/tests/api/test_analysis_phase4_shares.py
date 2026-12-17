"""第四阶段默认关闭的外部只读分享链接与受控 iframe 嵌入端到端集成测试（Q47 / P4-03 / #363）。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from app.auth.guard import get_clock
from app.auth.permissions import (
    ANALYSIS_CANVAS_EXECUTE,
    ANALYSIS_CANVAS_MANAGE,
    ANALYSIS_CANVAS_READ,
    ANALYSIS_DATASET_READ,
)
from app.auth.tenant_audit import TenantAuditAction
from app.core.config_registry import ANALYSIS_EXTERNAL_SHARING_MODES_KEY
from app.core.config_store import ConfigStore, bind_config_store
from app.core.errors import AppError, ErrorCode
from app.core.logging import JsonLogFormatter
from app.core.redaction import redact_text, redact_url, redact_value
from app.core.secret_box import SecretBox, generate_encryption_key
from app.db.platform.accounts import PlatformAccount, PlatformAdmin
from app.db.platform.plans import Plan as PlatformPlan
from app.db.platform.tenants import TenantMembership, TenantMembershipStatus
from app.db.tenant.analysis import (
    AnalysisShareAccessOutcome,
    AnalysisShareLink,
    AnalysisShareLinkAccessLog,
    AnalysisShareTargetKind,
)
from app.db.tenant.audit import TenantAuditEvent
from app.db.tenant.rbac import EmployeeRoleAssignment, RolePermission
from app.main import create_app
from app.modules.analysis import phase4_shares_schemas as dto
from app.modules.analysis import shares_service
from app.tenancy import dispose_all_tenant_engines
from tests.api.test_analysis_chat import ANALYSIS
from tests.api.test_analysis_projects_and_policies_api import _grant_tenant_role
from tests.api.test_data_sources import _auth, _login_tenant, _make_settings
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import (
    GOLDEN_ACCOUNT_PASSWORD,
    build_golden_sample,
    cleanup_golden_sample,
)

_SHARE_LINKS_URL = f"{ANALYSIS}/share-links"
_PUBLIC_SHARE_PREFIX = "/api/v1/public/analysis-shares"


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def _login_platform(client: TestClient, *, username: str) -> str:
    client.cookies.clear()
    r1 = client.post("/api/v1/session/login", json={"login": username, "password": GOLDEN_ACCOUNT_PASSWORD})
    assert r1.status_code == 200, r1.text
    r2 = client.post("/api/v1/session/platform", headers=_auth(r1.json()["access_token"]))
    assert r2.status_code == 200, r2.text
    client.cookies.clear()
    return str(r2.json()["access_token"])


def _find_platform_admin_username(platform_url: str) -> str:
    eng = create_engine(platform_url, poolclass=NullPool)
    try:
        with eng.connect() as conn:
            uname = conn.execute(
                sa.select(PlatformAccount.username)
                .join(PlatformAdmin, PlatformAdmin.account_id == PlatformAccount.id)
                .limit(1)
            ).scalar_one()
            return str(uname)
    finally:
        eng.dispose()


def _set_tenant_sharing_modes(client: TestClient, headers: dict[str, str], modes: str) -> None:
    cur = client.get("/api/v1/tenant/settings", headers=headers)
    assert cur.status_code == 200, cur.text
    ver = int(cur.json()["config_version"])
    upd = client.put(
        "/api/v1/tenant/settings",
        headers=headers,
        json={
            "expected_version": ver,
            "changes": [
                {
                    "key": ANALYSIS_EXTERNAL_SHARING_MODES_KEY,
                    "action": "set",
                    "value": modes,
                }
            ],
        },
    )
    assert upd.status_code == 200, upd.text


def _set_platform_sharing_modes(client: TestClient, headers: dict[str, str], modes: str) -> None:
    cur = client.get("/api/v1/platform/settings", headers=headers)
    assert cur.status_code == 200, cur.text
    ver = int(cur.json()["config_version"])
    upd = client.put(
        "/api/v1/platform/settings",
        headers=headers,
        json={
            "expected_version": ver,
            "changes": [
                {
                    "key": ANALYSIS_EXTERNAL_SHARING_MODES_KEY,
                    "action": "set",
                    "value": modes,
                }
            ],
        },
    )
    assert upd.status_code == 200, upd.text


def _create_market_file_dataset(
    client: TestClient,
    headers: dict[str, str],
    *,
    name: str,
    project_id: str | None = None,
    policies: list[dict[str, object]] | None = None,
) -> tuple[str, int]:
    csv_text = "city,store,price\n北京,朝阳门店,120\n北京,海淀门店,180\n上海,浦东门店,210\n"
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


def _create_agg_canvas(
    client: TestClient,
    headers: dict[str, str],
    *,
    name: str,
    dataset_id: str,
    project_id: str | None = None,
) -> str:
    payload: dict[str, object] = {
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
                    "target": "agg",
                    "target_port": "main",
                    "ordinal": 0,
                }
            ],
        },
    }
    if project_id is not None:
        payload["project_id"] = project_id
    resp = client.post(f"{ANALYSIS}/canvases", headers=headers, json=payload)
    assert resp.status_code == 200, resp.text
    return str(resp.json()["id"])


def _create_published_report(
    client: TestClient,
    headers: dict[str, str],
    *,
    title: str,
    canvas_id: str,
    project_id: str | None = None,
) -> tuple[str, int]:
    body: dict[str, object] = {
        "title": title,
        "mode": "static",
        "blocks": [
            {
                "block_id": "intro",
                "block_type": "text",
                "title": "摘要",
                "content": "各城市门店价格汇总分析",
            },
            {
                "block_id": "tbl_city",
                "block_type": "canvas_table",
                "title": "城市汇总",
                "canvas_id": canvas_id,
                "node_id": "agg",
                "port": "output",
            },
        ],
    }
    if project_id is not None:
        body["project_id"] = project_id
    r_create = client.post(f"{ANALYSIS}/reports", headers=headers, json=body)
    assert r_create.status_code == 200, r_create.text
    report_id = str(r_create.json()["id"])
    r_pub = client.post(
        f"{ANALYSIS}/reports/{report_id}/publish",
        headers=headers,
        json={"version": 1, "publish_note": "首版发布"},
    )
    assert r_pub.status_code == 200, r_pub.text
    return report_id, int(r_pub.json()["publish_version"])


def _create_dashboard(
    client: TestClient,
    headers: dict[str, str],
    *,
    name: str,
    canvas_id: str,
    node_id: str = "agg",
    project_id: str | None = None,
) -> str:
    body: dict[str, object] = {
        "name": name,
        "layout": {
            "columns": 12,
            "widgets": [
                {
                    "widget_id": "w_note",
                    "title": "说明",
                    "widget_type": "text",
                    "text_content": "外部只读仪表盘视图",
                },
                {
                    "widget_id": "w_city",
                    "title": "城市价格总计",
                    "widget_type": "table",
                    "canvas_id": canvas_id,
                    "node_id": node_id,
                    "port": "output",
                },
            ],
        },
        "global_filters": [],
    }
    if project_id is not None:
        body["project_id"] = project_id
    resp = client.post(f"{ANALYSIS}/dashboards", headers=headers, json=body)
    assert resp.status_code == 200, resp.text
    return str(resp.json()["id"])


# ---------------------------------------------------------------------------
# 1. 纯单元测试：frame_ancestors 严格校验、安全响应头、HMAC IP 摘要、滑窗限流与未就绪阻断
# ---------------------------------------------------------------------------


def test_share_link_schema_frame_ancestors_headers_ip_hash_and_rate_limit(platform_db_url: str) -> None:
    """校验 Q47 协议红线：HTTPS 白名单、去重保序、响应头隔离、HMAC IP 摘要、PG18 滑窗限流与 ConfigStore fail-closed。"""
    future = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)

    # allow_embed=False 禁止填写 frame_ancestors
    with pytest.raises(ValidationError):
        dto.CreateShareLinkRequest(
            target_kind=AnalysisShareTargetKind.REPORT_SNAPSHOT,
            target_id=UUID(int=1),
            expires_at=future,
            allow_embed=False,
            frame_ancestors=["https://portal.example.com"],
        )

    # allow_embed=True 至少需要 1 个合法 HTTPS 来源
    with pytest.raises(ValidationError):
        dto.CreateShareLinkRequest(
            target_kind=AnalysisShareTargetKind.REPORT_SNAPSHOT,
            target_id=UUID(int=1),
            expires_at=future,
            allow_embed=True,
            frame_ancestors=[],
        )

    # 拒绝无时区 expires_at
    with pytest.raises(ValidationError):
        dto.CreateShareLinkRequest(
            target_kind=AnalysisShareTargetKind.REPORT_SNAPSHOT,
            target_id=UUID(int=1),
            expires_at=datetime(2026, 12, 20, 12, 0, 0),
            allow_embed=False,
        )

    # 严格拦截非法 frame_ancestors（http、通配符、self、data/js、路径/参数/userinfo、控制字符、IP、localhost、越界端口）
    bad_origins = [
        "http://portal.example.com",
        "*",
        "https://*",
        "https://*.example.com",
        "'self'",
        "'none'",
        "data:text/html",
        "javascript:alert(1)",
        "https://portal.example.com/",
        "https://portal.example.com/path",
        "https://portal.example.com?x=1",
        "https://portal.example.com#frag",
        "https://user@portal.example.com",
        "https://portal..example.com",
        "https://127.0.0.1",
        "https://[::1]",
        "https://localhost",
        "https://portal.example.com:0",
        "https://portal.example.com:65536",
        "https://portal.example.com; script-src 'unsafe-inline'",
        "https://portal.example.com https://other.example.com",
        "https://portal.example.com\r\nX-Injected: 1",
    ]
    for bad in bad_origins:
        with pytest.raises(ValidationError):
            dto.CreateShareLinkRequest(
                target_kind=AnalysisShareTargetKind.REPORT_SNAPSHOT,
                target_id=UUID(int=1),
                expires_at=future,
                allow_embed=True,
                frame_ancestors=[bad],
            )

    # 合法 HTTPS 来源规范化、端口 443 归一化并去重保序
    req = dto.CreateShareLinkRequest(
        target_kind=AnalysisShareTargetKind.REPORT_SNAPSHOT,
        target_id=UUID(int=1),
        expires_at=future,
        allow_embed=True,
        frame_ancestors=[
            "https://Portal.Example.COM:443",
            "https://bi.example.com:8443",
            "https://portal.example.com",
        ],
    )
    assert req.frame_ancestors == ["https://portal.example.com", "https://bi.example.com:8443"]

    # 安全响应头：默认禁止嵌入 + 嵌入开启下发精确白名单且不含 X-Frame-Options
    default_hdrs = shares_service.build_public_share_security_headers(allow_embed=False)
    assert default_hdrs["Cache-Control"] == "no-store"
    assert default_hdrs["Referrer-Policy"] == "no-referrer"
    assert default_hdrs["X-Content-Type-Options"] == "nosniff"
    assert default_hdrs["Content-Security-Policy"] == "default-src 'none'; frame-ancestors 'none'"
    assert default_hdrs["X-Frame-Options"] == "DENY"

    embed_hdrs = shares_service.build_public_share_security_headers(
        allow_embed=True,
        frame_ancestors=["https://portal.example.com", "https://bi.example.com:8443"],
    )
    assert embed_hdrs["Cache-Control"] == "no-store"
    assert embed_hdrs["Referrer-Policy"] == "no-referrer"
    assert embed_hdrs["X-Content-Type-Options"] == "nosniff"
    assert (
        embed_hdrs["Content-Security-Policy"]
        == "default-src 'none'; frame-ancestors https://portal.example.com https://bi.example.com:8443"
    )
    assert "X-Frame-Options" not in embed_hdrs

    # HMAC-SHA256 客户端 IP 摘要（零明文 IP、确定性 64 位小写 hex）
    enc_key = generate_encryption_key()
    dummy_settings = _make_settings(
        "postgresql+psycopg://postgres:postgres@localhost:5432/postgres",
        secrets.token_hex(32),
        enc_key,
    )
    box = SecretBox(enc_key)
    ip_hash = shares_service.compute_client_ip_hash("203.0.113.42", settings=dummy_settings, box=box)
    assert ip_hash is not None
    assert len(ip_hash) == 64
    assert "203.0.113.42" not in ip_hash
    assert ip_hash == shares_service.compute_client_ip_hash("203.0.113.42", settings=dummy_settings, box=box)
    assert shares_service.compute_client_ip_hash(None, settings=dummy_settings, box=box) is None
    assert shares_service.compute_client_ip_hash("   ", settings=dummy_settings, box=box) is None

    # PG18 跨实例共享滑窗限流：60 次放行，第 61 次抛 429 RATE_LIMITED，滑出窗口后恢复（BL-034）
    from app.db.platform.session import create_platform_engine, create_platform_session_factory

    async def _verify_pg_rate_limit() -> None:
        p_eng = create_platform_engine(platform_db_url)
        p_factory = create_platform_session_factory(p_eng)
        t0 = datetime(2026, 12, 15, 10, 0, 0, tzinfo=UTC)
        try:
            async with p_factory() as p_sess:
                for _ in range(60):
                    await shares_service._check_public_share_rate_limit(
                        p_sess,
                        tenant_code="alpha",
                        client_ip_hash=ip_hash,
                        now=t0,
                        headers=default_hdrs,
                    )
                with pytest.raises(AppError) as rl_exc:
                    await shares_service._check_public_share_rate_limit(
                        p_sess,
                        tenant_code="alpha",
                        client_ip_hash=ip_hash,
                        now=t0 + timedelta(seconds=10),
                        headers=default_hdrs,
                    )
                assert rl_exc.value.code is ErrorCode.RATE_LIMITED
                assert rl_exc.value.detail is not None
                assert int(str(rl_exc.value.detail["retry_after_seconds"])) >= 1
                assert rl_exc.value.headers is not None
                assert rl_exc.value.headers["Cache-Control"] == "no-store"
                assert "Retry-After" in rl_exc.value.headers

                # 61 秒后窗口滑动恢复
                await shares_service._check_public_share_rate_limit(
                    p_sess,
                    tenant_code="alpha",
                    client_ip_hash=ip_hash,
                    now=t0 + timedelta(seconds=61),
                    headers=default_hdrs,
                )
        finally:
            await p_eng.dispose()

    asyncio.run(_verify_pg_rate_limit())

    # ConfigStore 未就绪时必须 fail-closed，绝不 fail-open
    unready_store = ConfigStore(
        platform_engine=None,
        secret_box=box,
        strict_tenant_loaded=True,
    )
    with bind_config_store(unready_store), pytest.raises(AppError) as unready_exc:
        asyncio.run(shares_service.read_tenant_external_sharing_policy(UUID(int=9)))
    assert unready_exc.value.code is ErrorCode.SYSTEM_MAINTENANCE


# ---------------------------------------------------------------------------
# 2. 端到端 HTTP 集成测试：默认关闭、报告外链、受控嵌入、平台/租户熔断、撤销/过期/次数耗尽
# ---------------------------------------------------------------------------


def test_share_links_default_closed_report_snapshot_embed_kill_switch_and_lifecycle(
    platform_admin_url: str,
) -> None:
    """真实 PG18 端到端验证（覆盖用例 1–5）：
    1. 租户默认关闭外链时创建被拒（403）；
    2. 管理员显式开启 `link` 后可创建静态报告快照外链，明文令牌仅返回一次、列表零令牌/哈希、公开路由附安全响应头；
    3. 开启 `link,embed` 后支持严格 HTTPS `frame_ancestors`（拒 `*` / `http://`），返回精确 CSP 且校验 Origin；
    4. 租户或平台关闭外链开关后，存量有效外链即时失效并写 `denied` 台账与 SYSTEM 审计；
    5. 即时撤销（幂等且不物理删除）、过期、`max_views` 耗尽后即时失效并留存访问台账。
    """
    now_box = [datetime.now(UTC)]

    with temporary_platform_database(platform_admin_url) as (_db_name, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        tenant_a = sample.tenants["A"]
        tenant_a_db_url = make_url(p_url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
        platform_admin_username = _find_platform_admin_username(p_url)
        settings = _make_settings(p_url, secrets.token_hex(32), generate_encryption_key())
        app = create_app(settings=settings)
        app.dependency_overrides[get_clock] = lambda: lambda: now_box[0]

        try:
            with TestClient(app, base_url="https://testserver") as client:
                admin_tok = _login_tenant(
                    client,
                    username=tenant_a.initial_admin_username,
                    tenant_id=tenant_a.tenant_id,
                )
                admin_hdr = _auth(admin_tok)
                plat_tok = _login_platform(client, username=platform_admin_username)
                plat_hdr = _auth(plat_tok)

                # 准备持久化市场数据集、画布与已发布的静态分析报告 v1
                ds_id, _ = _create_market_file_dataset(client, admin_hdr, name="外链市场价表")
                canvas_id = _create_agg_canvas(client, admin_hdr, name="城市均价画布", dataset_id=ds_id)
                report_id, publish_ver = _create_published_report(
                    client,
                    admin_hdr,
                    title="Q4 城市价格静态报告",
                    canvas_id=canvas_id,
                )

                # [用例 1] 默认关闭：列表显示关闭状态，创建外链返回 403 PERMISSION_DENIED
                list_closed = client.get(_SHARE_LINKS_URL, headers=admin_hdr)
                assert list_closed.status_code == 200, list_closed.text
                assert list_closed.json()["sharing_enabled"] is False
                assert list_closed.json()["embed_enabled"] is False

                default_create = client.post(
                    _SHARE_LINKS_URL,
                    headers=admin_hdr,
                    json={
                        "target_kind": "report_snapshot",
                        "target_id": report_id,
                        "target_version": publish_ver,
                        "expires_at": (now_box[0] + timedelta(days=3)).isoformat(),
                    },
                )
                assert default_create.status_code == 403, default_create.text
                assert default_create.json()["code"] == ErrorCode.PERMISSION_DENIED.value

                # [用例 2] 租户管理员显式开启 `link`：可创建静态报告外链，禁 embed，列表不含令牌或哈希
                _set_tenant_sharing_modes(client, admin_hdr, "link")

                # 超出租户最长有效天数（默认 30 天）返回 422
                too_long = client.post(
                    _SHARE_LINKS_URL,
                    headers=admin_hdr,
                    json={
                        "target_kind": "report_snapshot",
                        "target_id": report_id,
                        "expires_at": (now_box[0] + timedelta(days=31)).isoformat(),
                    },
                )
                assert too_long.status_code == 422, too_long.text

                # 仅开启 link 时，请求 allow_embed=True 必须 403 拒绝
                embed_before_enable = client.post(
                    _SHARE_LINKS_URL,
                    headers=admin_hdr,
                    json={
                        "target_kind": "report_snapshot",
                        "target_id": report_id,
                        "expires_at": (now_box[0] + timedelta(days=3)).isoformat(),
                        "allow_embed": True,
                        "frame_ancestors": ["https://portal.example.com"],
                    },
                )
                assert embed_before_enable.status_code == 403, embed_before_enable.text

                # 创建普通只读外链
                created_resp = client.post(
                    _SHARE_LINKS_URL,
                    headers=admin_hdr,
                    json={
                        "target_kind": "report_snapshot",
                        "target_id": report_id,
                        "target_version": publish_ver,
                        "title": "对外只读周报链接",
                        "expires_at": (now_box[0] + timedelta(days=3)).isoformat(),
                    },
                )
                assert created_resp.status_code == 200, created_resp.text
                created = created_resp.json()
                share_token = str(created["share_token"])
                share_link_id = str(created["item"]["id"])
                token_sha = hashlib.sha256(share_token.encode("utf-8")).hexdigest()
                assert share_token.startswith("shr_")
                assert created["item"]["token_prefix"] == share_token[:8]
                assert created["public_path"] == f"/share/{tenant_a.code}/{share_token}"
                assert created["api_path"] == f"{_PUBLIC_SHARE_PREFIX}/{tenant_a.code}/{share_token}"

                # 列表严禁回显明文 token 或 token_hash
                listed = client.get(_SHARE_LINKS_URL, headers=admin_hdr)
                assert listed.status_code == 200, listed.text
                listed_raw = json.dumps(listed.json(), ensure_ascii=False)
                assert share_token not in listed_raw
                assert token_sha not in listed_raw
                assert listed.json()["sharing_enabled"] is True
                assert listed.json()["embed_enabled"] is False

                # 匿名公开访问（不带 Authorization）返回只读成果与完整安全响应头
                pub_resp = client.get(f"{_PUBLIC_SHARE_PREFIX}/{tenant_a.code}/{share_token}")
                assert pub_resp.status_code == 200, pub_resp.text
                assert pub_resp.headers["cache-control"] == "no-store"
                assert pub_resp.headers["referrer-policy"] == "no-referrer"
                assert pub_resp.headers["x-content-type-options"] == "nosniff"
                assert pub_resp.headers["content-security-policy"] == "default-src 'none'; frame-ancestors 'none'"
                assert pub_resp.headers["x-frame-options"] == "DENY"
                pub_data = pub_resp.json()
                assert pub_data["share_link_id"] == share_link_id
                assert pub_data["tenant_code"] == tenant_a.code
                assert pub_data["target_kind"] == "report_snapshot"
                assert pub_data["view_count"] == 1
                assert len(pub_data["report_blocks"]) == 2
                # 不泄露内部账号、员工、画布编号或令牌哈希
                pub_text = json.dumps(pub_data, ensure_ascii=False)
                assert str(tenant_a.initial_admin_account_id) not in pub_text
                assert canvas_id not in pub_text
                assert token_sha not in pub_text

                # 非嵌入外链请求 ?embed=true 被拒并附带默认安全头
                non_embed_try = client.get(f"{_PUBLIC_SHARE_PREFIX}/{tenant_a.code}/{share_token}?embed=true")
                assert non_embed_try.status_code == 403, non_embed_try.text
                assert non_embed_try.headers["content-security-policy"] == "default-src 'none'; frame-ancestors 'none'"
                assert non_embed_try.headers["cache-control"] == "no-store"

                # [用例 3] 开启 `link,embed`：拒绝 * 和 http://，接受精确 HTTPS 白名单并下发精确 CSP
                _set_tenant_sharing_modes(client, admin_hdr, "link,embed")

                for bad_origin in ("*", "http://portal.example.com"):
                    bad_embed = client.post(
                        _SHARE_LINKS_URL,
                        headers=admin_hdr,
                        json={
                            "target_kind": "report_snapshot",
                            "target_id": report_id,
                            "expires_at": (now_box[0] + timedelta(days=3)).isoformat(),
                            "allow_embed": True,
                            "frame_ancestors": [bad_origin],
                        },
                    )
                    assert bad_embed.status_code == 422, f"应拒绝非法来源 {bad_origin}：{bad_embed.text}"

                embed_created = client.post(
                    _SHARE_LINKS_URL,
                    headers=admin_hdr,
                    json={
                        "target_kind": "report_snapshot",
                        "target_id": report_id,
                        "expires_at": (now_box[0] + timedelta(days=3)).isoformat(),
                        "allow_embed": True,
                        "frame_ancestors": ["https://portal.example.com", "https://bi.example.com:8443"],
                    },
                )
                assert embed_created.status_code == 200, embed_created.text
                embed_token = str(embed_created.json()["share_token"])
                embed_link_id = str(embed_created.json()["item"]["id"])

                # 合法嵌入来源返回精确 CSP frame-ancestors 且不发 X-Frame-Options
                embed_ok = client.get(
                    f"{_PUBLIC_SHARE_PREFIX}/{tenant_a.code}/{embed_token}?embed=true",
                    headers={"Origin": "https://portal.example.com"},
                )
                assert embed_ok.status_code == 200, embed_ok.text
                assert (
                    embed_ok.headers["content-security-policy"]
                    == "default-src 'none'; frame-ancestors https://portal.example.com https://bi.example.com:8443"
                )
                assert "x-frame-options" not in {k.lower() for k in embed_ok.headers}
                assert embed_ok.headers["cache-control"] == "no-store"
                assert embed_ok.headers["referrer-policy"] == "no-referrer"

                # 回归（R1 阻塞 2）：查看器 SPA 发起同源 API GET 携带自身 /share/... Referer 时不得误判返回 403
                embed_same_origin_ref = client.get(
                    f"{_PUBLIC_SHARE_PREFIX}/{tenant_a.code}/{embed_token}?embed=true",
                    headers={"Referer": f"https://testserver/share/{tenant_a.code}/{embed_token}?embed=true"},
                )
                assert embed_same_origin_ref.status_code == 200, embed_same_origin_ref.text
                assert (
                    embed_same_origin_ref.headers["content-security-policy"]
                    == "default-src 'none'; frame-ancestors https://portal.example.com https://bi.example.com:8443"
                )
                assert "x-frame-options" not in {k.lower() for k in embed_same_origin_ref.headers}
                views_before_policy = int(embed_same_origin_ref.json()["view_count"])

                # 回归（R1 阻塞 2）：auth_request 内部嵌入策略端点按链接实时返回动态白名单，且不递增 view_count
                policy_allowed = client.get(
                    f"{_PUBLIC_SHARE_PREFIX}/embed-policy",
                    headers={
                        "X-Share-Tenant": tenant_a.code,
                        "X-Share-Token": embed_token,
                        "X-Share-Embed": "true",
                        "X-Share-Parent-Referer": "https://portal.example.com/dashboard",
                    },
                )
                assert policy_allowed.status_code == 204
                assert (
                    policy_allowed.headers["x-share-frame-ancestors"]
                    == "https://portal.example.com https://bi.example.com:8443"
                )
                assert policy_allowed.headers["x-share-frame-options"] == "ALLOW_CSP_ONLY"
                assert policy_allowed.headers["cache-control"] == "no-store"
                assert policy_allowed.headers["referrer-policy"] == "no-referrer"

                # 非嵌入普通外链、缺 embed=true、非法父站 Referer、无效令牌均 fail-closed 返回 'none' + DENY
                for bad_headers in (
                    {"X-Share-Tenant": tenant_a.code, "X-Share-Token": embed_token, "X-Share-Embed": "false"},
                    {"X-Share-Tenant": tenant_a.code, "X-Share-Token": share_token, "X-Share-Embed": "true"},
                    {
                        "X-Share-Tenant": tenant_a.code,
                        "X-Share-Token": embed_token,
                        "X-Share-Embed": "true",
                        "X-Share-Parent-Referer": "https://evil.example.com/attack",
                    },
                    {
                        "X-Share-Tenant": tenant_a.code,
                        "X-Share-Token": "shr_invalid_token_xyz",
                        "X-Share-Embed": "true",
                    },
                ):
                    policy_denied = client.get(f"{_PUBLIC_SHARE_PREFIX}/embed-policy", headers=bad_headers)
                    assert policy_denied.status_code == 204
                    assert policy_denied.headers["x-share-frame-ancestors"] == "'none'"
                    assert policy_denied.headers["x-share-frame-options"] == "DENY"

                # 确认 embed-policy 调用从未递增 view_count
                listed_after_policy = client.get(_SHARE_LINKS_URL, headers=admin_hdr).json()["items"]
                embed_row = next(item for item in listed_after_policy if item["id"] == embed_link_id)
                assert int(embed_row["view_count"]) == views_before_policy

                # 未在白名单内的显式跨站 Origin 仍直接拒绝并回落 frame-ancestors 'none'
                embed_bad_origin = client.get(
                    f"{_PUBLIC_SHARE_PREFIX}/{tenant_a.code}/{embed_token}?embed=true",
                    headers={"Origin": "https://evil.example.com"},
                )
                assert embed_bad_origin.status_code == 403, embed_bad_origin.text
                assert (
                    embed_bad_origin.headers["content-security-policy"] == "default-src 'none'; frame-ancestors 'none'"
                )
                assert embed_bad_origin.headers["x-frame-options"] == "DENY"

                # [用例 4] 租户或平台关闭外链开关后，存量有效外链立刻失效并记录 denied 台账与 SYSTEM 审计
                _set_tenant_sharing_modes(client, admin_hdr, "none")
                after_tenant_kill = client.get(f"{_PUBLIC_SHARE_PREFIX}/{tenant_a.code}/{share_token}")
                assert after_tenant_kill.status_code == 403, after_tenant_kill.text
                assert after_tenant_kill.headers["cache-control"] == "no-store"
                assert (
                    after_tenant_kill.headers["content-security-policy"] == "default-src 'none'; frame-ancestors 'none'"
                )

                # 租户重新开启后恢复，再由平台级收紧为 none 触发全平台即时熔断
                _set_tenant_sharing_modes(client, admin_hdr, "link,embed")
                recovered = client.get(f"{_PUBLIC_SHARE_PREFIX}/{tenant_a.code}/{share_token}")
                assert recovered.status_code == 200, recovered.text

                _set_platform_sharing_modes(client, plat_hdr, "none")
                after_plat_kill = client.get(f"{_PUBLIC_SHARE_PREFIX}/{tenant_a.code}/{share_token}")
                assert after_plat_kill.status_code == 403, after_plat_kill.text

                # 恢复平台配置以便继续测试生命周期
                _set_platform_sharing_modes(client, plat_hdr, "link,embed")

                # 核对访问台账与租户审计均已记录 denied（含 sharing_disabled）
                logs_resp = client.get(f"{_SHARE_LINKS_URL}/{share_link_id}/access-logs", headers=admin_hdr)
                assert logs_resp.status_code == 200, logs_resp.text
                log_items = logs_resp.json()["items"]
                denied_reasons = [item["denied_reason"] for item in log_items if item["outcome"] == "denied"]
                assert denied_reasons.count("sharing_disabled") >= 2
                # 验证 IP 仅存 64 位 HMAC 摘要且不含明文 IP
                for log_entry in log_items:
                    if log_entry["client_ip_hash"] is not None:
                        assert len(log_entry["client_ip_hash"]) == 64

                # [用例 5] max_views 耗尽、过期与即时撤销（只撤销不物理删除）
                # 5a. max_views = 1
                one_shot = client.post(
                    _SHARE_LINKS_URL,
                    headers=admin_hdr,
                    json={
                        "target_kind": "report_snapshot",
                        "target_id": report_id,
                        "expires_at": (now_box[0] + timedelta(days=1)).isoformat(),
                        "max_views": 1,
                    },
                )
                assert one_shot.status_code == 200, one_shot.text
                one_shot_token = str(one_shot.json()["share_token"])
                one_shot_id = str(one_shot.json()["item"]["id"])
                assert client.get(f"{_PUBLIC_SHARE_PREFIX}/{tenant_a.code}/{one_shot_token}").status_code == 200
                exhausted_resp = client.get(f"{_PUBLIC_SHARE_PREFIX}/{tenant_a.code}/{one_shot_token}")
                assert exhausted_resp.status_code == 404, exhausted_resp.text
                one_shot_logs = client.get(f"{_SHARE_LINKS_URL}/{one_shot_id}/access-logs", headers=admin_hdr).json()[
                    "items"
                ]
                assert any(
                    item["outcome"] == "denied" and item["denied_reason"] == "max_views_exhausted"
                    for item in one_shot_logs
                )

                # 5b. 过期失效（短有效期 5 分钟，推进时钟 6 分钟后即失效且不影响管理员 15 分钟访问令牌）
                short_lived = client.post(
                    _SHARE_LINKS_URL,
                    headers=admin_hdr,
                    json={
                        "target_kind": "report_snapshot",
                        "target_id": report_id,
                        "expires_at": (now_box[0] + timedelta(minutes=5)).isoformat(),
                    },
                )
                assert short_lived.status_code == 200, short_lived.text
                short_token = str(short_lived.json()["share_token"])
                short_id = str(short_lived.json()["item"]["id"])
                assert client.get(f"{_PUBLIC_SHARE_PREFIX}/{tenant_a.code}/{short_token}").status_code == 200

                now_box[0] = now_box[0] + timedelta(minutes=6)
                expired_resp = client.get(f"{_PUBLIC_SHARE_PREFIX}/{tenant_a.code}/{short_token}")
                assert expired_resp.status_code == 404, expired_resp.text
                short_logs_resp = client.get(f"{_SHARE_LINKS_URL}/{short_id}/access-logs", headers=admin_hdr)
                assert short_logs_resp.status_code == 200, short_logs_resp.text
                short_logs = short_logs_resp.json()["items"]
                assert any(
                    item["outcome"] == "denied" and item["denied_reason"] == "link_expired" for item in short_logs
                )

                # 5c. 即时撤销（幂等、不物理删除、保留日志与审计）
                revoke_1 = client.post(
                    f"{_SHARE_LINKS_URL}/{embed_link_id}/revoke",
                    headers=admin_hdr,
                    json={"reason": "合作期结束即时撤销"},
                )
                assert revoke_1.status_code == 200, revoke_1.text
                assert revoke_1.json()["status"] == "revoked"
                assert revoke_1.json()["is_active"] is False
                assert revoke_1.json()["revoke_reason"] == "合作期结束即时撤销"

                # 二次撤销幂等
                revoke_2 = client.post(
                    f"{_SHARE_LINKS_URL}/{embed_link_id}/revoke",
                    headers=admin_hdr,
                    json={"reason": "重复提交"},
                )
                assert revoke_2.status_code == 200, revoke_2.text
                assert revoke_2.json()["status"] == "revoked"
                assert revoke_2.json()["revoke_reason"] == "合作期结束即时撤销"

                revoked_access = client.get(f"{_PUBLIC_SHARE_PREFIX}/{tenant_a.code}/{embed_token}")
                assert revoked_access.status_code == 404, revoked_access.text
                embed_logs = client.get(f"{_SHARE_LINKS_URL}/{embed_link_id}/access-logs", headers=admin_hdr).json()[
                    "items"
                ]
                assert any(
                    item["outcome"] == "denied" and item["denied_reason"] == "link_revoked" for item in embed_logs
                )

                # 核验数据库留痕：外链未物理删除，访问台账与 SYSTEM 级审计完整落库
                eng = create_engine(tenant_a_db_url, poolclass=NullPool)
                try:
                    with eng.connect() as conn:
                        link_exists = conn.execute(
                            sa.select(AnalysisShareLink.id).where(AnalysisShareLink.id == UUID(embed_link_id))
                        ).scalar_one_or_none()
                        assert link_exists is not None
                        denied_log_cnt = conn.execute(
                            sa.select(sa.func.count(AnalysisShareLinkAccessLog.id)).where(
                                AnalysisShareLinkAccessLog.share_link_id == UUID(share_link_id),
                                AnalysisShareLinkAccessLog.outcome == AnalysisShareAccessOutcome.DENIED.value,
                            )
                        ).scalar_one()
                        assert int(denied_log_cnt) >= 2
                        audit_actions = set(
                            conn.execute(
                                sa.select(TenantAuditEvent.action).where(
                                    TenantAuditEvent.action.in_(
                                        [
                                            TenantAuditAction.ANALYSIS_SHARE_LINK_CREATE.value,
                                            TenantAuditAction.ANALYSIS_SHARE_LINK_REVOKE.value,
                                            TenantAuditAction.ANALYSIS_SHARE_LINK_ACCESS.value,
                                        ]
                                    )
                                )
                            ).scalars()
                        )
                        assert audit_actions == {
                            TenantAuditAction.ANALYSIS_SHARE_LINK_CREATE.value,
                            TenantAuditAction.ANALYSIS_SHARE_LINK_REVOKE.value,
                            TenantAuditAction.ANALYSIS_SHARE_LINK_ACCESS.value,
                        }
                finally:
                    eng.dispose()
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


# ---------------------------------------------------------------------------
# 3. 端到端 HTTP 集成测试：创建者撤权失效、仪表盘与禁临时 Excel、跨租户隔离、商业套餐配额上限
# ---------------------------------------------------------------------------


def test_share_links_creator_revocation_dashboard_temp_excel_cross_tenant_and_plan_quota(
    platform_admin_url: str,
) -> None:
    """真实 PG18 端到端验证（覆盖用例 6–9）：
    6. 撤销创建者来源 `export` 或 `read` 权限（或停用租户成员）后，存量报告/仪表盘外链立刻失效且不返回业务数据；
    7. 禁止包含未持久化临时 `ExcelNode` 的仪表盘创建外链（422）；
    8. 仪表盘外链公开只读访问 + 跨租户令牌隔离（租户 A 令牌用租户 B `tenant_code` 访问必 404）；
    9. 超出 `Plan.max_analysis_share_links` 套餐上限返回 403 `PLAN_LIMIT_EXCEEDED`，撤销后释放配额。
    """
    now_box = [datetime.now(UTC)]

    with temporary_platform_database(platform_admin_url) as (_db_name, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        tenant_a = sample.tenants["A"]
        tenant_b = sample.tenants["B"]
        tenant_a_db_url = make_url(p_url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
        creator_acc = sample.accounts["赵磊"]
        creator_emp = creator_acc.employee_ids_by_tenant["A"]

        # 给创建者赵磊授予分析查看/执行/管理与数据集读权，用于验证创建者来源撤权后外链立即失效
        _grant_tenant_role(
            tenant_a_db_url,
            employee_id=creator_emp,
            department_id=tenant_a.departments["sales_1"],
            permission_codes=[
                ANALYSIS_CANVAS_READ,
                ANALYSIS_CANVAS_EXECUTE,
                ANALYSIS_CANVAS_MANAGE,
                ANALYSIS_DATASET_READ,
            ],
        )

        settings = _make_settings(p_url, secrets.token_hex(32), generate_encryption_key())
        app = create_app(settings=settings)
        app.dependency_overrides[get_clock] = lambda: lambda: now_box[0]

        try:
            with TestClient(app, base_url="https://testserver") as client:
                admin_tok = _login_tenant(
                    client,
                    username=tenant_a.initial_admin_username,
                    tenant_id=tenant_a.tenant_id,
                )
                admin_hdr = _auth(admin_tok)
                creator_tok = _login_tenant(
                    client,
                    username=creator_acc.username,
                    tenant_id=tenant_a.tenant_id,
                )
                creator_hdr = _auth(creator_tok)

                _set_tenant_sharing_modes(client, admin_hdr, "link,embed")

                # 管理员创建共享项目并邀请赵磊作为 editor，同时创建持久化文件数据集并授予赵磊 read + run + export
                proj_resp = client.post(
                    f"{ANALYSIS}/projects",
                    headers=admin_hdr,
                    json={
                        "name": "外链协作项目",
                        "members": [
                            {
                                "grantee_type": "employee",
                                "grantee_id": str(creator_emp),
                                "include_descendants": False,
                                "role": "editor",
                            }
                        ],
                    },
                )
                assert proj_resp.status_code == 200, proj_resp.text
                project_id = str(proj_resp.json()["id"])

                def _replace_creator_ops(ds_id: str, ds_ver: int, ops: list[str]) -> int:
                    r = client.put(
                        f"{ANALYSIS}/datasets/{ds_id}/policies",
                        headers=admin_hdr,
                        json={
                            "version": ds_ver,
                            "policies": [
                                {
                                    "project_id": project_id,
                                    "grantee_type": "employee",
                                    "grantee_id": str(creator_emp),
                                    "include_descendants": False,
                                    "effect": "allow",
                                    "row_scope_mode": "all_rows",
                                    "row_scope_config": {},
                                    "field_policies": {},
                                    "allowed_operations": ops,
                                    "model_access_level": "summary",
                                }
                            ],
                        },
                    )
                    assert r.status_code == 200, r.text
                    pol_list = client.get(f"{ANALYSIS}/datasets/{ds_id}/policies", headers=admin_hdr)
                    assert pol_list.status_code == 200, pol_list.text
                    return int(pol_list.json()["version"])

                ds_id, ds_ver = _create_market_file_dataset(
                    client,
                    admin_hdr,
                    name="跨租户隔离价格表",
                    project_id=project_id,
                    policies=[
                        {
                            "project_id": project_id,
                            "grantee_type": "employee",
                            "grantee_id": str(creator_emp),
                            "include_descendants": False,
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "row_scope_config": {},
                            "field_policies": {},
                            "allowed_operations": ["read", "run", "export"],
                            "model_access_level": "summary",
                        }
                    ],
                )

                # 赵磊在项目内创建画布、静态报告快照 v1 与仪表盘 D1
                canvas_id = _create_agg_canvas(
                    client,
                    creator_hdr,
                    name="项目汇总画布",
                    dataset_id=ds_id,
                    project_id=project_id,
                )
                report_id, publish_ver = _create_published_report(
                    client,
                    creator_hdr,
                    title="项目发布报告",
                    canvas_id=canvas_id,
                    project_id=project_id,
                )
                dashboard_id = _create_dashboard(
                    client,
                    creator_hdr,
                    name="项目只读仪表盘",
                    canvas_id=canvas_id,
                    project_id=project_id,
                )

                # 赵磊分别创建静态报告外链（开启受控嵌入以验证降权同步关闭 embed-policy）与仪表盘外链
                r_link = client.post(
                    _SHARE_LINKS_URL,
                    headers=creator_hdr,
                    json={
                        "target_kind": "report_snapshot",
                        "target_id": report_id,
                        "target_version": publish_ver,
                        "expires_at": (now_box[0] + timedelta(days=5)).isoformat(),
                        "allow_embed": True,
                        "frame_ancestors": ["https://portal.example.com"],
                    },
                )
                assert r_link.status_code == 200, r_link.text
                report_token = str(r_link.json()["share_token"])
                report_link_id = str(r_link.json()["item"]["id"])

                d_link = client.post(
                    _SHARE_LINKS_URL,
                    headers=creator_hdr,
                    json={
                        "target_kind": "dashboard",
                        "target_id": dashboard_id,
                        "expires_at": (now_box[0] + timedelta(days=5)).isoformat(),
                    },
                )
                assert d_link.status_code == 200, d_link.text
                dash_token = str(d_link.json()["share_token"])
                dash_link_id = str(d_link.json()["item"]["id"])

                # [用例 8] 仪表盘公开只读访问成功，且跨租户令牌隔离（租户 A 令牌 + 租户 B tenant_code 必 404）
                dash_pub = client.get(f"{_PUBLIC_SHARE_PREFIX}/{tenant_a.code}/{dash_token}")
                assert dash_pub.status_code == 200, dash_pub.text
                dash_body = dash_pub.json()
                assert dash_body["target_kind"] == "dashboard"
                assert dash_body["view_count"] == 1
                assert len(dash_body["dashboard_widgets"]) == 2
                city_widget = next(w for w in dash_body["dashboard_widgets"] if w["widget_id"] == "w_city")
                assert city_widget["status"] == "ok"
                assert city_widget["row_count"] == 2
                # 不泄露内部画布编号与员工编号
                dash_text = json.dumps(dash_body, ensure_ascii=False)
                assert canvas_id not in dash_text
                assert str(creator_emp) not in dash_text

                cross_tenant = client.get(f"{_PUBLIC_SHARE_PREFIX}/{tenant_b.code}/{dash_token}")
                assert cross_tenant.status_code == 404, cross_tenant.text
                assert cross_tenant.headers["cache-control"] == "no-store"
                assert cross_tenant.headers["content-security-policy"] == "default-src 'none'; frame-ancestors 'none'"

                unknown_tenant = client.get(f"{_PUBLIC_SHARE_PREFIX}/nonexistent_tenant/{dash_token}")
                assert unknown_tenant.status_code == 404, unknown_tenant.text

                # [用例 6] 撤销创建者来源 export 权限 -> 报告与仪表盘存量外链立刻失效且不返回业务数据
                ds_ver = _replace_creator_ops(ds_id, ds_ver, ["read", "run"])
                for tok_check in (report_token, dash_token):
                    revoked_exp = client.get(f"{_PUBLIC_SHARE_PREFIX}/{tenant_a.code}/{tok_check}")
                    assert revoked_exp.status_code in {403, 404}, revoked_exp.text
                    assert "北京" not in revoked_exp.text
                    assert "上海" not in revoked_exp.text
                    assert "report_blocks" not in revoked_exp.json()
                    assert "dashboard_widgets" not in revoked_exp.json()

                # 恢复 export 但撤销 read 权限 -> 同样立刻失效且不返回业务数据
                ds_ver = _replace_creator_ops(ds_id, ds_ver, ["run", "export"])
                for tok_check in (report_token, dash_token):
                    revoked_read = client.get(f"{_PUBLIC_SHARE_PREFIX}/{tenant_a.code}/{tok_check}")
                    assert revoked_read.status_code in {403, 404}, revoked_read.text
                    assert "北京" not in revoked_read.text
                    assert "上海" not in revoked_read.text

                # 核对拒绝访问台账留痕
                r_logs = client.get(f"{_SHARE_LINKS_URL}/{report_link_id}/access-logs", headers=admin_hdr).json()[
                    "items"
                ]
                assert len([x for x in r_logs if x["outcome"] == "denied"]) >= 2

                # 恢复全部权限，验证外链与 embed-policy 正常；再单撤 analysis:canvas:manage -> 403 且 DENY
                ds_ver = _replace_creator_ops(ds_id, ds_ver, ["read", "run", "export"])
                assert client.get(f"{_PUBLIC_SHARE_PREFIX}/{tenant_a.code}/{report_token}").status_code == 200
                assert client.get(f"{_PUBLIC_SHARE_PREFIX}/{tenant_a.code}/{dash_token}").status_code == 200
                pre_manage_policy = client.get(
                    f"{_PUBLIC_SHARE_PREFIX}/embed-policy",
                    headers={
                        "X-Share-Tenant": tenant_a.code,
                        "X-Share-Token": report_token,
                        "X-Share-Embed": "true",
                    },
                )
                assert pre_manage_policy.status_code == 204
                assert pre_manage_policy.headers["x-share-frame-ancestors"] == "https://portal.example.com"
                assert pre_manage_policy.headers["x-share-frame-options"] == "ALLOW_CSP_ONLY"

                # 回归（R1 阻塞 3）：仅移除创建者角色的 analysis:canvas:manage，保留 read/execute/来源 read+run+export
                t_eng = create_engine(tenant_a_db_url, poolclass=NullPool)
                removed_manage_role_ids: list[UUID] = []
                try:
                    with t_eng.begin() as conn:
                        assigned_role_ids = sa.select(EmployeeRoleAssignment.role_id).where(
                            EmployeeRoleAssignment.employee_id == creator_emp
                        )
                        rows = conn.execute(
                            sa.select(RolePermission.role_id).where(
                                RolePermission.role_id.in_(assigned_role_ids),
                                RolePermission.permission_code == ANALYSIS_CANVAS_MANAGE,
                            )
                        ).scalars()
                        removed_manage_role_ids = list(rows)
                        assert removed_manage_role_ids, "测试前置：创建者角色应持有 analysis:canvas:manage"
                        conn.execute(
                            sa.delete(RolePermission).where(
                                RolePermission.role_id.in_(removed_manage_role_ids),
                                RolePermission.permission_code == ANALYSIS_CANVAS_MANAGE,
                            )
                        )
                        conn.execute(sa.text("UPDATE policy_version SET version = version + 1"))

                    for tok_check, lid_check in ((report_token, report_link_id), (dash_token, dash_link_id)):
                        revoked_manage = client.get(f"{_PUBLIC_SHARE_PREFIX}/{tenant_a.code}/{tok_check}")
                        assert revoked_manage.status_code == 403, revoked_manage.text
                        assert "北京" not in revoked_manage.text
                        assert "上海" not in revoked_manage.text
                        assert "report_blocks" not in revoked_manage.json()
                        assert "dashboard_widgets" not in revoked_manage.json()
                        logs_after = client.get(
                            f"{_SHARE_LINKS_URL}/{lid_check}/access-logs", headers=admin_hdr
                        ).json()["items"]
                        assert any(
                            item["outcome"] == "denied" and item["denied_reason"] == "canvas_manage_revoked"
                            for item in logs_after
                        )

                    revoked_embed_policy = client.get(
                        f"{_PUBLIC_SHARE_PREFIX}/embed-policy",
                        headers={
                            "X-Share-Tenant": tenant_a.code,
                            "X-Share-Token": report_token,
                            "X-Share-Embed": "true",
                        },
                    )
                    assert revoked_embed_policy.status_code == 204
                    assert revoked_embed_policy.headers["x-share-frame-ancestors"] == "'none'"
                    assert revoked_embed_policy.headers["x-share-frame-options"] == "DENY"
                finally:
                    with t_eng.begin() as conn:
                        for role_id_val in removed_manage_role_ids:
                            conn.execute(
                                sa.insert(RolePermission).values(
                                    role_id=role_id_val,
                                    permission_code=ANALYSIS_CANVAS_MANAGE,
                                )
                            )
                        conn.execute(sa.text("UPDATE policy_version SET version = version + 1"))
                    t_eng.dispose()

                # 恢复 analysis:canvas:manage 后两类外链恢复可用；再停用创建者租户成员资格 -> 立刻 403
                assert client.get(f"{_PUBLIC_SHARE_PREFIX}/{tenant_a.code}/{report_token}").status_code == 200
                assert client.get(f"{_PUBLIC_SHARE_PREFIX}/{tenant_a.code}/{dash_token}").status_code == 200

                p_eng = create_engine(p_url, poolclass=NullPool)
                try:
                    with p_eng.begin() as conn:
                        conn.execute(
                            sa.update(TenantMembership)
                            .where(
                                TenantMembership.tenant_id == tenant_a.tenant_id,
                                TenantMembership.account_id == creator_acc.account_id,
                            )
                            .values(status=TenantMembershipStatus.DISABLED)
                        )
                    disabled_member = client.get(f"{_PUBLIC_SHARE_PREFIX}/{tenant_a.code}/{report_token}")
                    assert disabled_member.status_code == 403, disabled_member.text
                    assert "北京" not in disabled_member.text
                finally:
                    with p_eng.begin() as conn:
                        conn.execute(
                            sa.update(TenantMembership)
                            .where(
                                TenantMembership.tenant_id == tenant_a.tenant_id,
                                TenantMembership.account_id == creator_acc.account_id,
                            )
                            .values(status=TenantMembershipStatus.ACTIVE)
                        )
                    p_eng.dispose()

                # [用例 7] 禁止包含未持久化临时 ExcelNode 的仪表盘创建外链（422 temp_excel_not_shareable）
                excel_canvas = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=admin_hdr,
                    json={
                        "name": "含临时表格画布",
                        "project_id": project_id,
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
                assert excel_canvas.status_code == 200, excel_canvas.text
                excel_canvas_id = str(excel_canvas.json()["id"])
                excel_dashboard_id = _create_dashboard(
                    client,
                    admin_hdr,
                    name="临时表格仪表盘",
                    canvas_id=excel_canvas_id,
                    node_id="tmp_excel",
                    project_id=project_id,
                )

                excel_share = client.post(
                    _SHARE_LINKS_URL,
                    headers=admin_hdr,
                    json={
                        "target_kind": "dashboard",
                        "target_id": excel_dashboard_id,
                        "expires_at": (now_box[0] + timedelta(days=3)).isoformat(),
                    },
                )
                assert excel_share.status_code == 422, excel_share.text
                assert excel_share.json()["code"] == ErrorCode.VALIDATION_FAILED.value
                assert excel_share.json()["detail"]["reason"] == "temp_excel_not_shareable"

                # [用例 9] 超过商业套餐 max_analysis_share_links 上限返回 403 PLAN_LIMIT_EXCEEDED，撤销后释放配额
                # 当前租户 A 已有 2 条有效外链（report_link_id + dash_link_id），将套餐上限调为 2
                p_eng_quota = create_engine(p_url, poolclass=NullPool)
                try:
                    with p_eng_quota.begin() as conn:
                        conn.execute(
                            sa.update(PlatformPlan)
                            .where(PlatformPlan.id == sample.plan_id)
                            .values(max_analysis_share_links=2)
                        )
                finally:
                    p_eng_quota.dispose()

                over_quota = client.post(
                    _SHARE_LINKS_URL,
                    headers=creator_hdr,
                    json={
                        "target_kind": "report_snapshot",
                        "target_id": report_id,
                        "expires_at": (now_box[0] + timedelta(days=2)).isoformat(),
                    },
                )
                assert over_quota.status_code == 403, over_quota.text
                assert over_quota.json()["code"] == ErrorCode.PLAN_LIMIT_EXCEEDED.value, over_quota.text

                # 撤销 1 条有效外链后应立即释放名额，允许新建
                rev_slot = client.post(
                    f"{_SHARE_LINKS_URL}/{dash_link_id}/revoke",
                    headers=admin_hdr,
                    json={"reason": "释放外链套餐名额"},
                )
                assert rev_slot.status_code == 200, rev_slot.text

                within_quota = client.post(
                    _SHARE_LINKS_URL,
                    headers=creator_hdr,
                    json={
                        "target_kind": "report_snapshot",
                        "target_id": report_id,
                        "expires_at": (now_box[0] + timedelta(days=2)).isoformat(),
                    },
                )
                assert within_quota.status_code == 200, within_quota.text
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_public_share_token_redacted_from_access_logs_and_exhausted_quota_released(
    platform_admin_url: str,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """回归验证：
    1) 外链明文令牌绝不写入 RequestIdMiddleware app.access 访问日志、JsonLogFormatter 输出或 redact_url；
    2) max_views 已耗尽的外链不再占用商业套餐 max_analysis_share_links 配额。
    """
    sample_token = "shr_AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"
    assert sample_token not in redact_text(f"/api/v1/public/analysis-shares/demo/{sample_token}")
    assert sample_token not in redact_url(f"https://app.example.com/share/demo/{sample_token}?embed=true")
    redacted_dict = redact_value(
        {"share_token": sample_token, "path": f"/api/v1/public/analysis-shares/demo/{sample_token}"}
    )
    assert isinstance(redacted_dict, dict)
    assert sample_token not in str(redacted_dict)

    storage_root = tmp_path / "files_p4_share_log_redact"
    storage_root.mkdir()
    with temporary_platform_database(platform_admin_url) as (_, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        tenant_a = sample.tenants["A"]
        settings = _make_settings(p_url, secrets.token_hex(32), generate_encryption_key()).model_copy(
            update={"file_storage_root": storage_root}
        )
        t0 = datetime(2026, 12, 20, 10, 0, 0, tzinfo=UTC)
        now_box = [t0]

        p_eng = create_engine(p_url, poolclass=NullPool)
        try:
            with p_eng.begin() as conn:
                conn.execute(
                    sa.update(PlatformPlan).where(PlatformPlan.id == sample.plan_id).values(max_analysis_share_links=1)
                )
        finally:
            p_eng.dispose()

        app = create_app(settings=settings)
        app.dependency_overrides[get_clock] = lambda: lambda: now_box[0]
        try:
            with TestClient(app, base_url="https://testserver") as client:
                admin_hdr = _auth(
                    _login_tenant(client, username=tenant_a.initial_admin_username, tenant_id=tenant_a.tenant_id)
                )
                _set_tenant_sharing_modes(client, admin_hdr, "link")

                proj_resp = client.post(
                    f"{ANALYSIS}/projects",
                    headers=admin_hdr,
                    json={"name": "外链脱敏与配额项目"},
                )
                assert proj_resp.status_code == 200, proj_resp.text
                project_id = str(proj_resp.json()["id"])
                proj_detail = client.get(f"{ANALYSIS}/projects/{project_id}", headers=admin_hdr)
                assert proj_detail.status_code == 200, proj_detail.text
                admin_emp = str(proj_detail.json()["members"][0]["grantee_id"])
                ds_id, _ = _create_market_file_dataset(
                    client,
                    admin_hdr,
                    name="脱敏测试数据集",
                    project_id=project_id,
                    policies=[
                        {
                            "project_id": project_id,
                            "grantee_type": "employee",
                            "grantee_id": str(admin_emp),
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "allowed_operations": ["read", "run", "export"],
                            "model_access_level": "summary",
                        }
                    ],
                )
                canvas_id = _create_agg_canvas(
                    client,
                    admin_hdr,
                    name="脱敏测试画布",
                    dataset_id=ds_id,
                    project_id=project_id,
                )
                report_id, _ = _create_published_report(
                    client,
                    admin_hdr,
                    title="脱敏测试静态报告",
                    canvas_id=canvas_id,
                    project_id=project_id,
                )

                created = client.post(
                    _SHARE_LINKS_URL,
                    headers=admin_hdr,
                    json={
                        "target_kind": "report_snapshot",
                        "target_id": report_id,
                        "title": "单次访问脱敏测试外链",
                        "expires_at": (now_box[0] + timedelta(days=1)).isoformat(),
                        "max_views": 1,
                    },
                )
                assert created.status_code == 200, created.text
                raw_token = str(created.json()["share_token"])
                assert raw_token.startswith("shr_")

                # 达到套餐上限 1 时新建必须被 403 PLAN_LIMIT_EXCEEDED 拦截（统一走 quotas_service）
                blocked_quota = client.post(
                    _SHARE_LINKS_URL,
                    headers=admin_hdr,
                    json={
                        "target_kind": "report_snapshot",
                        "target_id": report_id,
                        "expires_at": (now_box[0] + timedelta(days=1)).isoformat(),
                    },
                )
                assert blocked_quota.status_code == 403, blocked_quota.text
                assert blocked_quota.json()["code"] == ErrorCode.PLAN_LIMIT_EXCEEDED.value

                # 捕获 app.access 日志：分别执行一次放行 200 与一次耗尽拒绝 404，均严禁出现明文令牌
                formatter = JsonLogFormatter()
                with caplog.at_level(logging.INFO, logger="app.access"):
                    caplog.clear()
                    ok_pub = client.get(f"{_PUBLIC_SHARE_PREFIX}/{tenant_a.code}/{raw_token}")
                    assert ok_pub.status_code == 200, ok_pub.text
                    exhausted_pub = client.get(f"{_PUBLIC_SHARE_PREFIX}/{tenant_a.code}/{raw_token}")
                    assert exhausted_pub.status_code == 404, exhausted_pub.text

                    access_records = [r for r in caplog.records if r.name == "app.access"]
                    assert len(access_records) >= 2
                    for rec in access_records:
                        rec_path = str(getattr(rec, "path", ""))
                        assert raw_token not in rec_path
                        assert raw_token not in rec.getMessage()
                        formatted = formatter.format(rec)
                        assert raw_token not in formatted
                        assert f"/api/v1/public/analysis-shares/{tenant_a.code}/[凭据]" in formatted

                # max_views=1 耗尽后，套餐配额与用量汇总均自动释放，允许创建新外链
                quotas_after = client.get(f"{ANALYSIS}/quotas", headers=admin_hdr)
                assert quotas_after.status_code == 200, quotas_after.text
                share_item = next(i for i in quotas_after.json()["items"] if i["key"] == "analysis_share_links")
                assert share_item["used"] == 0

                recreated = client.post(
                    _SHARE_LINKS_URL,
                    headers=admin_hdr,
                    json={
                        "target_kind": "report_snapshot",
                        "target_id": report_id,
                        "expires_at": (now_box[0] + timedelta(days=1)).isoformat(),
                    },
                )
                assert recreated.status_code == 200, recreated.text
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))
