"""V2-Pack 4 租户只读业务数据源管理与外部 PG->DuckDB->Polars 端到端集成测试（INV-1, INV-2, INV-5, INV-6）。"""

from __future__ import annotations

import asyncio
import json
import secrets
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime
from unittest.mock import patch
from uuid import UUID, uuid4

import polars as pl
import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql as pg_sql
from pydantic import SecretStr
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from app.auth.guard import build_cli_tenant_context, get_clock
from app.auth.permissions import (
    DATA_SOURCE_MANAGE,
    DATA_SOURCE_READ,
    ORG_DEPARTMENT_READ,
)
from app.auth.tenant_audit import TenantAuditAction
from app.core.config_store import bind_config_store
from app.core.errors import ErrorCode
from app.core.secret_box import SecretBox, SecretBoxDecryptError, build_secret_aad, generate_encryption_key
from app.core.settings import AppEnv, Settings
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.tenant.audit import TenantAuditEvent
from app.db.tenant.data_sources import TenantDataSource
from app.engine.analytics.graph import PlanGraph
from app.engine.analytics.nodes import DatasetConfig, DatasetNode
from app.engine.analytics.plan import Plan
from app.engine.analytics.readonly_pg import PgTableExtractSpec
from app.engine.analytics.sandbox import aggregate_with_protection
from app.main import create_app
from app.modules.analysis import service as analysis_service
from app.modules.analysis import validation
from app.modules.analysis.schemas import Run
from app.modules.data_sources.connector import BusinessPgTarget, open_verified_readonly_pg_connection
from app.tenancy import TenantEnginePool, open_tenant_session, tenant_identity_marker
from tests.conftest import TEST_STORAGE_ROOT, temporary_platform_database
from tests.fixtures.permission_matrix_sample import (
    GOLDEN_ACCOUNT_PASSWORD,
    GoldenSample,
    build_golden_sample,
    cleanup_golden_sample,
)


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
def _temporary_external_pg_db(
    admin_url_raw: str,
    *,
    db_name: str,
    comment: str | None = None,
    init_sql: list[str] | None = None,
) -> Generator[tuple[str, int, str, str, str]]:
    """在真实 PostgreSQL 18 上创建一个独立外部业务库及专用只读登录角色，退出时自动清理。"""
    admin_url = make_url(admin_url_raw)
    host = admin_url.host or "localhost"
    port = int(admin_url.port or 5432)
    ro_user = f"biz_ro_{uuid4().hex[:10]}"
    ro_password = f"BizRoPass#{uuid4().hex[:12]}"

    admin_engine = create_engine(admin_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
    db_created = False
    role_created = False
    try:
        with admin_engine.connect() as conn:
            conn.execute(text(f"CREATE ROLE \"{ro_user}\" LOGIN PASSWORD '{ro_password}'"))
            role_created = True
            conn.execute(text(f'CREATE DATABASE "{db_name}"'))
            db_created = True
            if comment is not None:
                safe_comment = comment.replace("'", "''")
                conn.execute(text(f"COMMENT ON DATABASE \"{db_name}\" IS '{safe_comment}'"))

        target_engine = create_engine(admin_url.set(database=db_name), poolclass=NullPool)
        try:
            with target_engine.begin() as tconn:
                for stmt in init_sql or []:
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


def test_data_sources_crud_security_internal_db_guards_and_real_pg_duckdb_polars_pipeline(
    platform_admin_url: str,
) -> None:
    """全链路验收：CRUD/乐观锁/密钥脱敏/AAD跨租户绑定/反内部库与元数据拦截/服务账号403/真实PG->DuckDB->Polars。"""
    now_box = [datetime(2026, 12, 10, 9, 0, 0, tzinfo=UTC)]
    enc_key = generate_encryption_key()
    secret_box = SecretBox(enc_key)

    biz_db_name = f"biz_sales_{uuid4().hex[:8]}"
    disguised_tenant_db = f"neutral_marked_{uuid4().hex[:8]}"
    disguised_sentinel_db = f"neutral_sentinel_{uuid4().hex[:8]}"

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
            secret_id INTEGER PRIMARY KEY,
            secret_note VARCHAR(64) NOT NULL
        )
        """,
        """
        INSERT INTO monthly_sales VALUES
            ('E101', 'SALES_NORTH', '2026-10', 125000, 100000, 5),
            ('E102', 'SALES_NORTH', '2026-10', 145000, 100000, 10),
            ('E103', 'SALES_NORTH', '2026-10', 90000, 100000, 0),
            ('E201', 'SALES_SOUTH', '2026-10', 125000, 100000, 5),
            ('E202', 'SALES_SOUTH', '2026-10', 60000, 100000, -5),
            ('E203', 'SALES_SOUTH', '2026-10', 10000, 100000, -15)
        """,
        """
        INSERT INTO monthly_collections VALUES
            ('E101', '2026-10', 96000, 100000),
            ('E102', '2026-10', 90000, 100000),
            ('E103', '2026-10', 95000, 100000),
            ('E201', '2026-10', 98000, 100000),
            ('E202', '2026-10', 75000, 100000),
            ('E203', '2026-10', 50000, 100000)
        """,
        "INSERT INTO non_allowlisted_secret VALUES (1, 'top-secret')",
        "ALTER TABLE monthly_sales ADD COLUMN mapped_no text DEFAULT 'R1'",
    ]

    with (
        temporary_platform_database(platform_admin_url) as (platform_db_name, p_url),
        _temporary_external_pg_db(platform_admin_url, db_name=biz_db_name, init_sql=biz_init_sql) as (
            biz_host,
            biz_port,
            _biz_db,
            biz_user,
            biz_pass,
        ),
        _temporary_external_pg_db(
            platform_admin_url,
            db_name=disguised_tenant_db,
            comment=tenant_identity_marker(uuid4()),
            init_sql=["CREATE TABLE dummy_t (id INT)"],
        ) as (dt_host, dt_port, _dt_db, dt_user, dt_pass),
        _temporary_external_pg_db(
            platform_admin_url,
            db_name=disguised_sentinel_db,
            init_sql=["CREATE TABLE platform_accounts (id INT)"],
        ) as (ds_host, ds_port, _ds_db, ds_user, ds_pass),
    ):
        sample = asyncio.run(build_golden_sample(p_url))
        settings = _make_settings(p_url, secrets.token_hex(32), enc_key)
        app = create_app(settings=settings)
        app.dependency_overrides[get_clock] = lambda: lambda: now_box[0]
        tenant_a = sample.tenants["A"]
        tenant_b = sample.tenants["B"]

        try:
            with TestClient(app, base_url="https://testserver") as client:
                tok_a = _login_tenant(client, username=tenant_a.initial_admin_username, tenant_id=tenant_a.tenant_id)
                tok_b = _login_tenant(client, username=tenant_b.initial_admin_username, tenant_id=tenant_b.tenant_id)

                # --- 内部库防护 1：静态拦截 tenant_*、平台库名、恢复库名与云元数据/链路本地地址 ---
                for bad_label, bad_payload in (
                    (
                        "tenant_prefix",
                        {
                            "code": "bad_tenant_db",
                            "name": "非法租户库",
                            "host": biz_host,
                            "port": biz_port,
                            "database_name": f"tenant_{tenant_b.code}",
                            "schema_name": "public",
                            "username": biz_user,
                            "password": biz_pass,
                            "ssl_mode": "disable",
                        },
                    ),
                    (
                        "platform_db",
                        {
                            "code": "bad_platform_db",
                            "name": "非法平台库",
                            "host": biz_host,
                            "port": biz_port,
                            "database_name": platform_db_name,
                            "schema_name": "public",
                            "username": biz_user,
                            "password": biz_pass,
                            "ssl_mode": "disable",
                        },
                    ),
                    (
                        "restore_prev_db",
                        {
                            "code": "bad_restore_db",
                            "name": "非法恢复保留库",
                            "host": biz_host,
                            "port": biz_port,
                            "database_name": "zghmvp_restore_prev_deadbeef",
                            "schema_name": "public",
                            "username": biz_user,
                            "password": biz_pass,
                            "ssl_mode": "disable",
                        },
                    ),
                    (
                        "metadata_ip",
                        {
                            "code": "bad_meta_ip",
                            "name": "云元数据地址",
                            "host": "169.254.169.254",
                            "port": 5432,
                            "database_name": "sales_dw",
                            "schema_name": "public",
                            "username": "ro",
                            "password": "secret_password_1234",
                            "ssl_mode": "disable",
                        },
                    ),
                    (
                        "link_local_ip",
                        {
                            "code": "bad_ll_ip",
                            "name": "链路本地地址",
                            "host": "169.254.12.34",
                            "port": 5432,
                            "database_name": "sales_dw",
                            "schema_name": "public",
                            "username": "ro",
                            "password": "secret_password_1234",
                            "ssl_mode": "disable",
                        },
                    ),
                ):
                    resp_bad = client.post("/api/v1/tenant/data-sources", headers=_auth(tok_a), json=bad_payload)
                    assert resp_bad.status_code == 403, f"{bad_label} 应返回 403，实际：{resp_bad.text}"
                    assert resp_bad.json()["code"] == ErrorCode.PERMISSION_DENIED

                # --- P3-04 扩展只读连接器防护：拦截内网/本地/元数据 SSRF 主机，并拦截敏感凭据键 ---
                for ext_kind in ("http_json", "clickhouse_http", "remote_file_https"):
                    resp_ssrf = client.post(
                        "/api/v1/tenant/data-sources",
                        headers=_auth(tok_a),
                        json={
                            "code": f"ssrf_{ext_kind[:10]}",
                            "name": f"内网扩展源-{ext_kind}",
                            "db_kind": ext_kind,
                            "host": "127.0.0.1",
                            "port": 443,
                            "database_name": "default",
                            "schema_name": "public",
                            "username": "ro_user",
                            "password": "secret_password_1234",
                            "ssl_mode": "require",
                            "allowed_tables": ["monthly_sales"],
                            "connector_config": {"endpoint_path": "/api/v1"},
                        },
                    )
                    assert resp_ssrf.status_code == 403, f"{ext_kind} 内网主机应返回 403：{resp_ssrf.text}"
                    assert resp_ssrf.json()["code"] == ErrorCode.PERMISSION_DENIED

                    resp_secret = client.post(
                        "/api/v1/tenant/data-sources",
                        headers=_auth(tok_a),
                        json={
                            "code": f"sec_{ext_kind[:10]}",
                            "name": f"泄密配置-{ext_kind}",
                            "db_kind": ext_kind,
                            "host": "data.example.com",
                            "port": 443,
                            "database_name": "default",
                            "schema_name": "public",
                            "username": "ro_user",
                            "password": "secret_password_1234",
                            "ssl_mode": "require",
                            "allowed_tables": ["monthly_sales"],
                            "connector_config": {"api_token": "plain-secret"},
                        },
                    )
                    assert resp_secret.status_code == 422, f"{ext_kind} 敏感键应返回 422：{resp_secret.text}"
                    assert resp_secret.json()["code"] == ErrorCode.VALIDATION_FAILED
                resp_empty_list = client.get("/api/v1/tenant/data-sources", headers=_auth(tok_a))
                assert resp_empty_list.status_code == 200
                assert resp_empty_list.json()["total"] == 0

                # --- 内部库防护 2：实时连库探针拦截伪装名但带 zghmvp-tenant: 注释或 platform_accounts 哨兵表的库 ---
                for bad_live_payload in (
                    {
                        "host": dt_host,
                        "port": dt_port,
                        "database_name": disguised_tenant_db,
                        "schema_name": "public",
                        "username": dt_user,
                        "password": dt_pass,
                        "ssl_mode": "disable",
                    },
                    {
                        "host": ds_host,
                        "port": ds_port,
                        "database_name": disguised_sentinel_db,
                        "schema_name": "public",
                        "username": ds_user,
                        "password": ds_pass,
                        "ssl_mode": "disable",
                    },
                ):
                    resp_live = client.post(
                        "/api/v1/tenant/data-sources/preview-connection",
                        headers=_auth(tok_a),
                        json=bad_live_payload,
                    )
                    assert resp_live.status_code == 403, resp_live.text
                    assert resp_live.json()["code"] == ErrorCode.PERMISSION_DENIED
                    assert "禁止将系统内部平台库或租户库配置为业务数据源" in resp_live.json()["message"]

                # --- 正常业务库：预览连接 -> 新建 -> 列表/详情密码绝不泄露 ---
                r_preview = client.post(
                    "/api/v1/tenant/data-sources/preview-connection",
                    headers=_auth(tok_a),
                    json={
                        "host": biz_host,
                        "port": biz_port,
                        "database_name": biz_db_name,
                        "schema_name": "public",
                        "username": biz_user,
                        "password": biz_pass,
                        "ssl_mode": "disable",
                    },
                )
                assert r_preview.status_code == 200, r_preview.text
                assert r_preview.json()["ok"] is True

                r_create = client.post(
                    "/api/v1/tenant/data-sources",
                    headers=_auth(tok_a),
                    json={
                        "code": "sales_dw",
                        "name": "销售业务只读库",
                        "description": "用于销售分析",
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
                assert r_create.status_code == 201, r_create.text
                created = r_create.json()
                ds_id = created["id"]
                assert biz_pass not in r_create.text
                assert created["password_last4"] == biz_pass[-4:]
                assert created["password_masked"] == f"••••••••{biz_pass[-4:]}"
                assert created["version"] == 1

                # --- 跨租户物理隔离：租户 B 不可见租户 A 的数据源 ---
                r_list_b = client.get("/api/v1/tenant/data-sources", headers=_auth(tok_b))
                assert r_list_b.status_code == 200
                assert r_list_b.json()["total"] == 0
                r_get_b = client.get(f"/api/v1/tenant/data-sources/{ds_id}", headers=_auth(tok_b))
                assert r_get_b.status_code == 404

                # 分析只取逐列授权字段，映射失败必须拒绝整表，成功后只有本租户能看到定义。
                endpoint = "/api/v1/tenant/analysis/datasets"
                binding = {
                    "source_id": ds_id,
                    "table": "monthly_sales",
                    "employee_no_column": "employee_no",
                    "columns": {"sales_actual": "measure"},
                }
                payload = {
                    "name": "销售汇总",
                    "definition": {"kind": "external", "external": binding},
                    "grants": [
                        {
                            "grantee_type": "department",
                            "grantee_id": str(next(iter(tenant_a.departments.values()))),
                            "access_level": "read",
                        }
                    ],
                }
                bad = client.post(endpoint, headers=_auth(tok_a), json=payload)
                assert bad.json()["code"] == "VALIDATION_FAILED", bad.text
                binding["employee_no_column"] = "mapped_no"
                ok = client.post(endpoint, headers=_auth(tok_a), json=payload)
                assert ok.status_code == 200, ok.text
                datasets = client.get(endpoint, headers=_auth(tok_a))
                assert datasets.status_code == 200, datasets.text
                item = datasets.json()["items"][0]
                assert item["columns"] == {"sales_actual": "measure", "department_name": "dimension"}
                assert item["group_by"] == ["department_name"]
                assert item["filterable"] == []
                assert item["management"]["grants"][0]["access_level"] == "read"
                assert item["management"]["grants"][0]["display_name"] not in ("不可见", None, "")
                assert biz_pass not in datasets.text
                assert client.get(endpoint, headers=_auth(tok_b)).json()["items"] == []

                async def verify_views(identifiers: dict[str, UUID]) -> None:
                    engine = create_platform_engine(p_url)
                    factory = create_platform_session_factory(engine)
                    pool = TenantEnginePool()
                    try:
                        with bind_config_store(app.state.config_store):
                            async with (
                                factory() as ps,
                                open_tenant_session(tenant_a.tenant_id, platform_session=ps, engine_pool=pool) as ts,
                            ):
                                ctx = await build_cli_tenant_context(
                                    ps,
                                    ts,
                                    tenant_id=tenant_a.tenant_id,
                                    actor_account_id=tenant_a.initial_admin_account_id,
                                    clock=lambda: now_box[0],
                                )
                                await ts.rollback()
                                await ps.rollback()
                                aligned = await analysis_service._snapshot(ctx, ts, ps)
                                limits = validation.analysis_limits(aligned)
                                for source, identifier in identifiers.items():
                                    node = DatasetNode(
                                        id=source,
                                        type="dataset",
                                        config_version=1,
                                        config=DatasetConfig(dataset_id=identifier),
                                    )
                                    graph = PlanGraph(Plan(schema_version=2, nodes=[node], edges=[]))
                                    views = await validation.authorized_sources(
                                        aligned, ts, graph, app.state.secret_box, settings, request=Run(version=1)
                                    )
                                    view = views[identifier]
                                    assert not {"employee_name", "phone", "employee_no"}.intersection(
                                        view.frame.columns
                                    )
                                    if source == "external":
                                        assert view.frame.height == 6
                                        assert view.person_key == "mapped_no"
                                        assert view.dimensions == ("department_name",)
                                        (label,) = view.frame["department_name"].unique().to_list()
                                        assert label == "销售一部"
                                        result, small = aggregate_with_protection(
                                            "select department_name,count(*) from dataset group by department_name",
                                            view,
                                            limits,
                                        )
                                        assert small == 1
                                        assert result["metric_0"].to_list() == [None]
                                        assert result["suppressed"].to_list() == [True]
                                    if source == "employees":
                                        assert view.frame.height >= 5
                                        assert view.person_key == "person_key"
                    finally:
                        await pool.dispose_all()
                        await engine.dispose()

                ids = {"external": UUID(item["id"])}
                for kind in ("employees", "departments"):
                    created_view = client.post(
                        endpoint, headers=_auth(tok_a), json={"name": "内置视图", "definition": {"kind": kind}}
                    )
                    assert created_view.status_code == 200, created_view.text
                    ids[kind] = UUID(created_view.json()["id"])
                asyncio.run(verify_views(ids))
                _verify_canvas(client, p_url, biz_db_name, sample, ds_id, tok_a)
                removed = client.delete(f"{endpoint}/{item['id']}?version=1", headers=_auth(tok_a))
                assert removed.status_code == 200, removed.text

                # --- 已保存数据源连接测试 + 审计不含密码明文 ---
                r_test = client.post(f"/api/v1/tenant/data-sources/{ds_id}/test-connection", headers=_auth(tok_a))
                assert r_test.status_code == 200, r_test.text
                assert r_test.json()["ok"] is True
                assert biz_pass not in r_test.text

                r_after_test = client.get(f"/api/v1/tenant/data-sources/{ds_id}", headers=_auth(tok_a))
                assert r_after_test.status_code == 200
                assert r_after_test.json()["last_test_ok"] is True
                assert r_after_test.json()["last_tested_at"] is not None

                # --- 白名单表结构探测：只返回白名单表，绝不返回同 Schema 下的非白名单表 ---
                r_tables = client.get(f"/api/v1/tenant/data-sources/{ds_id}/tables", headers=_auth(tok_a))
                assert r_tables.status_code == 200, r_tables.text
                tables_body = r_tables.json()
                returned_table_names = [t["table_name"] for t in tables_body["tables"]]
                assert returned_table_names == ["monthly_sales", "monthly_collections"]
                assert "non_allowlisted_secret" not in r_tables.text
                assert all(t["exists_in_schema"] is True and len(t["columns"]) >= 4 for t in tables_body["tables"])

                # --- 编辑：省略密码保留原密文 + 乐观锁冲突返回 409 ---
                r_patch = client.patch(
                    f"/api/v1/tenant/data-sources/{ds_id}",
                    headers=_auth(tok_a),
                    json={
                        "expected_version": 1,
                        "name": "销售业务只读库（已更新）",
                        "description": "保持原密码不变",
                        "host": biz_host,
                        "port": biz_port,
                        "database_name": biz_db_name,
                        "schema_name": "public",
                        "username": biz_user,
                        "password": "",
                        "ssl_mode": "disable",
                        "allowed_tables": ["monthly_sales", "monthly_collections"],
                    },
                )
                assert r_patch.status_code == 200, r_patch.text
                assert r_patch.json()["version"] == 2
                assert r_patch.json()["password_last4"] == biz_pass[-4:]

                # 保留密码后再次连接测试依然成功
                r_test_kept = client.post(f"/api/v1/tenant/data-sources/{ds_id}/test-connection", headers=_auth(tok_a))
                assert r_test_kept.status_code == 200
                assert r_test_kept.json()["ok"] is True

                # 过期版本号 -> 409 OBJECT_VERSION_CONFLICT
                r_conflict = client.patch(
                    f"/api/v1/tenant/data-sources/{ds_id}",
                    headers=_auth(tok_a),
                    json={
                        "expected_version": 1,
                        "name": "过期提交",
                        "host": biz_host,
                        "port": biz_port,
                        "database_name": biz_db_name,
                        "schema_name": "public",
                        "username": biz_user,
                        "ssl_mode": "disable",
                        "allowed_tables": ["monthly_sales"],
                    },
                )
                assert r_conflict.status_code == 409
                assert r_conflict.json()["code"] == ErrorCode.OBJECT_VERSION_CONFLICT

                # --- 停用 / 启用 ---
                r_disable = client.post(
                    f"/api/v1/tenant/data-sources/{ds_id}/disable",
                    headers=_auth(tok_a),
                    json={"expected_version": 2},
                )
                assert r_disable.status_code == 200
                assert r_disable.json()["status"] == "disabled"
                assert r_disable.json()["version"] == 3

                r_enable = client.post(
                    f"/api/v1/tenant/data-sources/{ds_id}/enable",
                    headers=_auth(tok_a),
                    json={"expected_version": 3},
                )
                assert r_enable.status_code == 200
                assert r_enable.json()["status"] == "enabled"
                assert r_enable.json()["version"] == 4

                # --- 服务账号硬禁区：禁止创建带 data_source:* 的服务账号，且已有服务账号访问返回 403 ---
                r_ds_role = client.post(
                    "/api/v1/tenant/roles",
                    headers=_auth(tok_a),
                    json={
                        "code": "ds_manager_role",
                        "name": "数据源管理员",
                        "data_scope": {"type": "all"},
                        "permission_codes": [DATA_SOURCE_READ, DATA_SOURCE_MANAGE],
                        "field_policies": [],
                    },
                )
                assert r_ds_role.status_code == 201, r_ds_role.text
                ds_role_id = r_ds_role.json()["role_id"]

                r_sa_forbidden = client.post(
                    "/api/v1/tenant/service-accounts",
                    headers=_auth(tok_a),
                    json={
                        "code": "sa_try_ds",
                        "name": "越权服务账号",
                        "primary_department_id": str(tenant_a.departments["root"]),
                        "role_assignments": [
                            {"role_id": ds_role_id, "department_id": str(tenant_a.departments["root"])}
                        ],
                    },
                )
                assert r_sa_forbidden.status_code == 403, r_sa_forbidden.text
                assert r_sa_forbidden.json()["code"] == ErrorCode.PERMISSION_DENIED

                # 合法服务账号访问 /tenant/data-sources 同样被拒 403（绝不 500）
                r_ok_role = client.post(
                    "/api/v1/tenant/roles",
                    headers=_auth(tok_a),
                    json={
                        "code": "sa_org_reader",
                        "name": "部门只读",
                        "data_scope": {"type": "all"},
                        "permission_codes": [ORG_DEPARTMENT_READ],
                        "field_policies": [],
                    },
                )
                assert r_ok_role.status_code == 201
                r_sa = client.post(
                    "/api/v1/tenant/service-accounts",
                    headers=_auth(tok_a),
                    json={
                        "code": "sa_normal_ds_check",
                        "name": "普通服务账号",
                        "primary_department_id": str(tenant_a.departments["root"]),
                        "role_assignments": [
                            {
                                "role_id": r_ok_role.json()["role_id"],
                                "department_id": str(tenant_a.departments["root"]),
                            }
                        ],
                    },
                )
                assert r_sa.status_code == 201
                r_key = client.post(
                    f"/api/v1/tenant/service-accounts/{r_sa.json()['id']}/keys",
                    headers=_auth(tok_a),
                    json={"name": "test-key", "allowed_cidrs": []},
                )
                assert r_key.status_code == 201
                sa_raw_key = r_key.json()["raw_key"]
                for method, path, body in (
                    ("GET", "/api/v1/tenant/data-sources", None),
                    ("POST", f"/api/v1/tenant/data-sources/{ds_id}/test-connection", None),
                    ("GET", f"/api/v1/tenant/data-sources/{ds_id}/tables", None),
                ):
                    resp_sa = client.request(method, path, headers=_auth(sa_raw_key), json=body)
                    assert resp_sa.status_code == 403, f"服务账号调用 {method} {path} 应返 403，实际：{resp_sa.text}"
                    assert resp_sa.json()["code"] == ErrorCode.PERMISSION_DENIED

            # --- 核验数据库加密 AAD 绑定与租户审计日志绝不含明文密码 ---
            async def _verify_db_and_audit() -> None:
                p_eng = create_platform_engine(p_url)
                p_fac = create_platform_session_factory(p_eng)
                pool = TenantEnginePool()
                try:
                    async with (
                        p_fac() as p_sess,
                        open_tenant_session(tenant_a.tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
                    ):
                        ds_row = (
                            await t_sess.execute(select(TenantDataSource).where(TenantDataSource.id == UUID(ds_id)))
                        ).scalar_one()
                        # 正确租户 AAD 可解密
                        good_aad = build_secret_aad(
                            scope="tenant", key=f"data_source:{ds_row.code}", tenant_id=tenant_a.tenant_id
                        )
                        assert secret_box.decrypt(ds_row.encrypted_password, aad=good_aad) == biz_pass
                        # 跨租户 AAD 必然拒绝解密
                        wrong_aad = build_secret_aad(
                            scope="tenant", key=f"data_source:{ds_row.code}", tenant_id=tenant_b.tenant_id
                        )
                        with pytest.raises(SecretBoxDecryptError):
                            secret_box.decrypt(ds_row.encrypted_password, aad=wrong_aad)

                        audits = list(
                            (
                                await t_sess.execute(
                                    select(TenantAuditEvent).where(
                                        TenantAuditEvent.action.in_(
                                            [
                                                TenantAuditAction.DATA_SOURCE_CREATED.value,
                                                TenantAuditAction.DATA_SOURCE_UPDATED.value,
                                                TenantAuditAction.DATA_SOURCE_STATUS_CHANGED.value,
                                                TenantAuditAction.DATA_SOURCE_CONNECTION_TESTED.value,
                                            ]
                                        )
                                    )
                                )
                            )
                            .scalars()
                            .all()
                        )
                        assert len(audits) >= 5
                        for ev in audits:
                            assert biz_pass not in json.dumps(ev.detail, ensure_ascii=False)
                finally:
                    await pool.dispose_all()
                    await p_eng.dispose()

            asyncio.run(_verify_db_and_audit())

        finally:
            asyncio.run(cleanup_golden_sample(sample))


def test_r1_blockers_ssrf_password_redirect_pg_oid_and_conn_self_check(
    platform_admin_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R1 回归：SSRF 多主机/套接字/DNS 固定、留空改目标 422、PG OID 稀疏空值/全空/零行提取、连接级只读自检。"""
    import socket

    import app.modules.data_sources.connector as ds_connector
    from app.engine.analytics.readonly_pg import DuckDBSourceError, extract_tables_from_readonly_pg

    # === Blocker 1：单主机语法与 DNS 固定（hostaddr）回归 ===
    bad_hosts = (
        "nxdomain.invalid,169.254.169.254",
        "/var/run/postgresql",
        r"\\server\share",
        "user@169.254.169.254",
        "127.0.0.1:5432",
        "pg.internal:5432",
        "2852039166",
        "0xa9fea9fe",
        "0xa9.0xfe.0xa9.0xfe",
        "169.254.43518",
        "fe80::1%en0",
        "pg host.internal",
    )
    for bad in bad_hosts:
        with pytest.raises(ValueError, match="数据库主机地址格式无效"):
            ds_connector.validate_single_pg_host(bad)

    # DNS 失败绝不吞错进入 psycopg.connect
    connect_called = False

    def _boom_connect(*args: object, **kwargs: object) -> object:
        nonlocal connect_called
        connect_called = True
        raise AssertionError("DNS 失败或命中禁区后绝不可调用 psycopg.connect")

    def _fake_gai_fail(*args: object, **kwargs: object) -> list[object]:
        raise socket.gaierror(8, "nodename nor servname provided, or not known")

    monkeypatch.setattr(ds_connector.socket, "getaddrinfo", _fake_gai_fail)
    monkeypatch.setattr(ds_connector.psycopg, "connect", _boom_connect)
    dns_fail_res = ds_connector.probe_readonly_connection_sync(
        BusinessPgTarget(
            host="nxdomain.invalid",
            port=5432,
            database_name="sales_biz",
            schema_name="public",
            username="ro",
            password="Secret#Password2026",
            ssl_mode="disable",
        ),
        platform_database_name="platform_db",
    )
    assert dns_fail_res.ok is False
    assert dns_fail_res.message == "无法解析数据库主机地址"
    assert connect_called is False

    # DNS 返回混合 IP（任一命中 169.254.0.0/16）立即 403 且绝不调用 psycopg.connect
    def _fake_gai_rebind(*args: object, **kwargs: object) -> list[tuple[object, ...]]:
        return [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("10.0.10.21", 5432)),
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("169.254.169.254", 5432)),
        ]

    monkeypatch.setattr(ds_connector.socket, "getaddrinfo", _fake_gai_rebind)
    with pytest.raises(ds_connector.AppError) as rebind_exc:
        ds_connector.probe_readonly_connection_sync(
            BusinessPgTarget(
                host="rebind.example.internal",
                port=5432,
                database_name="sales_biz",
                schema_name="public",
                username="ro",
                password="Secret#Password2026",
                ssl_mode="disable",
            ),
            platform_database_name="platform_db",
        )
    assert rebind_exc.value.code is ErrorCode.PERMISSION_DENIED
    assert connect_called is False

    # DNS 返回安全 IP 时，psycopg.connect 必须收到 hostaddr=已核验IP
    captured_connect_kwargs: dict[str, object] = {}

    def _capture_connect(*args: object, **kwargs: object) -> object:
        captured_connect_kwargs.update(kwargs)
        raise psycopg.OperationalError("connection refused")

    def _fake_gai_safe(*args: object, **kwargs: object) -> list[tuple[object, ...]]:
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", 5432))]

    monkeypatch.setattr(ds_connector.socket, "getaddrinfo", _fake_gai_safe)
    monkeypatch.setattr(ds_connector.psycopg, "connect", _capture_connect)
    safe_dns_res = ds_connector.probe_readonly_connection_sync(
        BusinessPgTarget(
            host="biz-pg.internal",
            port=5432,
            database_name="sales_biz",
            schema_name="public",
            username="ro",
            password="Secret#Password2026",
            ssl_mode="prefer",
        ),
        platform_database_name="platform_db",
    )
    assert safe_dns_res.ok is False
    assert captured_connect_kwargs["host"] == "biz-pg.internal"
    assert captured_connect_kwargs["hostaddr"] == "127.0.0.1"
    monkeypatch.undo()

    # === Blocker 2（API 留空密码改目标/降 SSL 返回 422）+ Blocker 3 & 4（真实 PG OID 与连接自检）===
    r1_biz_db = f"biz_r1_{uuid4().hex[:8]}"
    with (
        temporary_platform_database(platform_admin_url) as (platform_db_name, platform_url),
        _temporary_external_pg_db(platform_admin_url, db_name=r1_biz_db) as (
            biz_host,
            biz_port,
            biz_db_name,
            biz_user,
            biz_pass,
        ),
    ):
        sample = asyncio.run(build_golden_sample(platform_url))
        try:
            # 在外部业务库中建 2 张覆盖 Blocker 3 的真实表（>100 行稀疏 NULL、全 NULL、0 行）
            admin_biz_dsn = (
                make_url(platform_admin_url)
                .set(drivername="postgresql", database=biz_db_name)
                .render_as_string(hide_password=False)
            )
            with psycopg.connect(admin_biz_dsn, autocommit=True) as admin_conn, admin_conn.cursor() as cur:
                cur.execute(
                    """
                    CREATE TABLE public.sparse_sales (
                        employee_no VARCHAR(32) NOT NULL,
                        effective_month VARCHAR(16) NOT NULL,
                        sales_actual NUMERIC(14, 2),
                        all_null_bonus NUMERIC(14, 2),
                        row_order INT NOT NULL,
                        is_active BOOLEAN NOT NULL,
                        biz_date DATE NOT NULL,
                        created_at TIMESTAMPTZ NOT NULL
                    )
                    """
                )
                rows_to_insert = [
                    (
                        f"E{idx:03d}",
                        "2026-10",
                        None if idx <= 105 else 5.5,
                        None,
                        idx,
                        True,
                        "2026-10-15",
                        "2026-10-15T08:00:00+00:00",
                    )
                    for idx in range(1, 116)
                ]
                cur.executemany(
                    """
                    INSERT INTO public.sparse_sales
                    (employee_no, effective_month, sales_actual, all_null_bonus,
                     row_order, is_active, biz_date, created_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    rows_to_insert,
                )
                cur.execute(
                    """
                    CREATE TABLE public.empty_metrics (
                        employee_no VARCHAR(32) NOT NULL,
                        sales_actual NUMERIC(14, 2),
                        cnt BIGINT
                    )
                    """
                )
                cur.execute(
                    pg_sql.SQL("GRANT SELECT ON ALL TABLES IN SCHEMA public TO {}").format(pg_sql.Identifier(biz_user))
                )

            # Blocker 3：真实只读 PG 提取 >100 行稀疏 NULL、全 NULL 与 0 行表，并在 DuckDB 中执行 SUM
            pg_target = BusinessPgTarget(
                host=biz_host,
                port=biz_port,
                database_name=biz_db_name,
                schema_name="public",
                username=biz_user,
                password=biz_pass,
                ssl_mode="disable",
            )
            with open_verified_readonly_pg_connection(pg_target, platform_database_name=platform_db_name) as (
                ro_conn,
                _ver,
            ):
                extracted = extract_tables_from_readonly_pg(
                    ro_conn,
                    schema_name="public",
                    allowed_tables=["sparse_sales", "empty_metrics"],
                    table_specs=[
                        PgTableExtractSpec(
                            table_name="sparse_sales",
                            columns=[
                                "employee_no",
                                "effective_month",
                                "sales_actual",
                                "all_null_bonus",
                                "row_order",
                                "is_active",
                                "biz_date",
                                "created_at",
                            ],
                        ),
                        PgTableExtractSpec(
                            table_name="empty_metrics",
                            columns=["employee_no", "sales_actual", "cnt"],
                        ),
                    ],
                )
                sparse_df = extracted["sparse_sales"]
                assert sparse_df.height == 115
                assert sparse_df.schema["sales_actual"] == pl.Float64
                assert sparse_df.schema["all_null_bonus"] == pl.Float64
                assert sparse_df.schema["row_order"] == pl.Int64
                assert sparse_df.schema["is_active"] == pl.Boolean
                assert sparse_df.schema["biz_date"] == pl.Date
                assert isinstance(sparse_df.schema["created_at"], pl.Datetime)

                # 保存分析画布时只读结构，即使行数上限小于实际行数，也应得到完全相同的列类型。
                schema_frame = extract_tables_from_readonly_pg(
                    ro_conn,
                    schema_name="public",
                    allowed_tables=["sparse_sales"],
                    table_specs=[PgTableExtractSpec(table_name="sparse_sales", columns=sparse_df.columns)],
                    schema_only=True,
                    max_rows=1,
                )["sparse_sales"]
                assert schema_frame.height == 0
                assert schema_frame.schema == sparse_df.schema

                empty_df = extracted["empty_metrics"]
                assert empty_df.height == 0
                assert empty_df.schema["employee_no"] == pl.String
                assert empty_df.schema["sales_actual"] == pl.Float64
                assert empty_df.schema["cnt"] == pl.Int64

                # 单表读取上限：超过上限直接拒绝，不把整表读入内存（115 行 > 临时上限 100 行）
                import app.engine.analytics.readonly_pg as readonly_pg

                # 分批边界之前整列为空，后续批次才出现数值。含整除末批、非整除末批和恰好达到上限。
                with monkeypatch.context() as batching:
                    for batch_size in (23, 32):
                        batching.setattr(readonly_pg, "_CONVERSION_BATCH_ROWS", batch_size)
                        batched = extract_tables_from_readonly_pg(
                            ro_conn,
                            schema_name="public",
                            allowed_tables=["sparse_sales", "empty_metrics"],
                            table_specs=[
                                PgTableExtractSpec(table_name="sparse_sales", columns=sparse_df.columns),
                                PgTableExtractSpec(table_name="empty_metrics", columns=empty_df.columns),
                            ],
                            max_rows=115,
                        )
                        assert batched["sparse_sales"].schema == sparse_df.schema
                        assert batched["sparse_sales"].sort("row_order").equals(sparse_df.sort("row_order"))
                        assert batched["empty_metrics"].schema == empty_df.schema
                        assert batched["empty_metrics"].height == 0
                    with pytest.raises(DuckDBSourceError, match="超过单表读取上限 114 行"):
                        extract_tables_from_readonly_pg(
                            ro_conn,
                            schema_name="public",
                            allowed_tables=["sparse_sales"],
                            table_specs=[PgTableExtractSpec(table_name="sparse_sales", columns=sparse_df.columns)],
                            max_rows=114,
                        )

                original_cap = readonly_pg.MAX_SOURCE_TABLE_ROWS
                monkeypatch.setattr(readonly_pg, "MAX_SOURCE_TABLE_ROWS", 100)
                with pytest.raises(DuckDBSourceError, match="超过单表读取上限 100 行"):
                    extract_tables_from_readonly_pg(
                        ro_conn,
                        schema_name="public",
                        allowed_tables=["sparse_sales"],
                        table_specs=[PgTableExtractSpec(table_name="sparse_sales", columns=["employee_no"])],
                    )
                monkeypatch.setattr(readonly_pg, "MAX_SOURCE_TABLE_ROWS", original_cap)
                with pytest.raises(DuckDBSourceError, match="超过单表读取上限 3 行"):
                    extract_tables_from_readonly_pg(
                        ro_conn,
                        schema_name="public",
                        allowed_tables=["sparse_sales"],
                        table_specs=[PgTableExtractSpec(table_name="sparse_sales", columns=["employee_no"])],
                        max_rows=3,
                    )

            # Blocker 4：非只读 pg_conn 直接传入 extract_tables_from_readonly_pg 必须被自检拦截
            with (
                psycopg.connect(admin_biz_dsn, autocommit=True) as rw_conn,
                pytest.raises(DuckDBSourceError, match="未启用只读事务模式"),
            ):
                extract_tables_from_readonly_pg(
                    rw_conn,
                    schema_name="public",
                    allowed_tables=["sparse_sales"],
                    table_specs=[PgTableExtractSpec(table_name="sparse_sales", columns=["employee_no"])],
                )

            # Blocker 4：含新增哨兵表（tenant_data_sources）的库即使只读连接也必须被自检拦截
            with psycopg.connect(admin_biz_dsn, autocommit=True) as admin_conn, admin_conn.cursor() as cur:
                cur.execute("CREATE TABLE public.tenant_data_sources (id INT)")
            with (
                psycopg.connect(
                    admin_biz_dsn,
                    options="-c default_transaction_read_only=on",
                    autocommit=True,
                ) as sentinel_ro_conn,
                pytest.raises(DuckDBSourceError, match="检测到系统内部表"),
            ):
                extract_tables_from_readonly_pg(
                    sentinel_ro_conn,
                    schema_name="public",
                    allowed_tables=["sparse_sales"],
                    table_specs=[PgTableExtractSpec(table_name="sparse_sales", columns=["employee_no"])],
                )

            # Blocker 1 & 2 API 层验证
            settings = Settings(
                app_env=AppEnv.TEST,
                platform_database_url=SecretStr(platform_url),
                token_signing_key=SecretStr(secrets.token_hex(32)),
                config_encryption_key=SecretStr(generate_encryption_key()),
                file_storage_root=TEST_STORAGE_ROOT,
            )
            app = create_app(settings=settings)
            tenant_a = sample.tenants["A"]
            with TestClient(app, base_url="https://testserver") as client:
                tok_a = _login_tenant(
                    client,
                    username=tenant_a.initial_admin_username,
                    tenant_id=tenant_a.tenant_id,
                )

                # Blocker 1 API：多主机逗号与 Unix 套接字直接 422 拦截
                for bad_host in ("nxdomain.invalid,169.254.169.254", "/var/run/postgresql", "2852039166"):
                    r_bad_host = client.post(
                        "/api/v1/tenant/data-sources/preview-connection",
                        headers=_auth(tok_a),
                        json={
                            "host": bad_host,
                            "port": 5432,
                            "database_name": "sales_db",
                            "schema_name": "public",
                            "username": "ro",
                            "password": "Pass#2026!",
                            "ssl_mode": "prefer",
                        },
                    )
                    assert r_bad_host.status_code == 422, r_bad_host.text
                    assert r_bad_host.json()["code"] == ErrorCode.VALIDATION_FAILED

                # 创建一个 ssl_mode=prefer 的数据源用于测试 Blocker 2
                r_created = client.post(
                    "/api/v1/tenant/data-sources",
                    headers=_auth(tok_a),
                    json={
                        "code": "redirect_guard_ds",
                        "name": "防外泄测试库",
                        "db_kind": "postgresql",
                        "host": "10.0.10.21",
                        "port": 5432,
                        "database_name": "sales_analytics",
                        "schema_name": "public",
                        "username": "ro_user",
                        "password": "StoredSecret#2026",
                        "ssl_mode": "prefer",
                        "allowed_tables": ["monthly_sales"],
                    },
                )
                assert r_created.status_code == 201, r_created.text
                ds_id = r_created.json()["id"]

                # Blocker 2：留空密码 + 改动 host/port/database_name/username 或降低 ssl_mode -> PATCH 与 preview 均 422
                redirect_mutations: list[dict[str, object]] = [
                    {"host": "10.0.10.99"},
                    {"port": 5433},
                    {"database_name": "other_db"},
                    {"username": "other_user"},
                    {"ssl_mode": "disable"},
                ]
                for delta in redirect_mutations:
                    patch_body: dict[str, object] = {
                        "expected_version": 1,
                        "name": "防外泄测试库",
                        "host": "10.0.10.21",
                        "port": 5432,
                        "database_name": "sales_analytics",
                        "schema_name": "public",
                        "username": "ro_user",
                        "password": "",
                        "ssl_mode": "prefer",
                        "allowed_tables": ["monthly_sales"],
                        **delta,
                    }
                    r_patch_deny = client.patch(
                        f"/api/v1/tenant/data-sources/{ds_id}",
                        headers=_auth(tok_a),
                        json=patch_body,
                    )
                    assert r_patch_deny.status_code == 422, f"delta={delta}: {r_patch_deny.text}"
                    assert r_patch_deny.json()["code"] == ErrorCode.VALIDATION_FAILED
                    assert any(f["loc"] == ["body", "password"] for f in r_patch_deny.json()["detail"]["fields"])

                    preview_body: dict[str, object] = {
                        "data_source_id": ds_id,
                        "host": "10.0.10.21",
                        "port": 5432,
                        "database_name": "sales_analytics",
                        "schema_name": "public",
                        "username": "ro_user",
                        "ssl_mode": "prefer",
                        **delta,
                    }
                    r_prev_deny = client.post(
                        "/api/v1/tenant/data-sources/preview-connection",
                        headers=_auth(tok_a),
                        json=preview_body,
                    )
                    assert r_prev_deny.status_code == 422, f"delta={delta}: {r_prev_deny.text}"
                    assert r_prev_deny.json()["code"] == ErrorCode.VALIDATION_FAILED
                    assert any(f["loc"] == ["body", "password"] for f in r_prev_deny.json()["detail"]["fields"])

                # 仅修改名称/白名单表并升级 SSL（prefer -> require）时仍允许留空复用原密码
                r_upgrade_ok = client.patch(
                    f"/api/v1/tenant/data-sources/{ds_id}",
                    headers=_auth(tok_a),
                    json={
                        "expected_version": 1,
                        "name": "防外泄测试库（升级 SSL）",
                        "host": "10.0.10.21",
                        "port": 5432,
                        "database_name": "sales_analytics",
                        "schema_name": "public",
                        "username": "ro_user",
                        "password": "",
                        "ssl_mode": "require",
                        "allowed_tables": ["monthly_sales", "monthly_collections"],
                    },
                )
                assert r_upgrade_ok.status_code == 200, r_upgrade_ok.text
                assert r_upgrade_ok.json()["ssl_mode"] == "require"
        finally:
            asyncio.run(cleanup_golden_sample(sample))


def _verify_canvas(
    client: TestClient, p_url: str, biz_db_name: str, sample: GoldenSample, ds_id: str, token: str
) -> None:
    """真实跨域运行、撤权与代码确认；只在本测试临时库内构造角色与业务映射。"""
    from app.engine.analytics.plan import digest

    tenant = sample.tenants["A"]
    admin = _auth(token)
    business = create_engine(make_url(p_url).set(database=biz_db_name), poolclass=NullPool)
    with business.begin() as c:
        c.execute(text("ALTER TABLE monthly_sales ADD COLUMN dept text"))
        c.execute(
            text("UPDATE monthly_sales SET dept=CASE WHEN employee_no LIKE 'E1%' THEN :a ELSE :b END"),
            {"a": str(tenant.departments["sales_1"]), "b": str(tenant.departments["sales_2"])},
        )
    database = create_engine(make_url(p_url).set(database=tenant.database_name), poolclass=NullPool)
    with database.begin() as c:
        for role in ("dept_manager", "staff"):
            for perm in (
                "analysis:dataset:read",
                "analysis:canvas:read",
                "analysis:canvas:execute",
                "analysis:canvas:manage",
                "org:department:read",
            ):
                c.execute(
                    text("INSERT INTO role_permissions(role_id,permission_code) VALUES (:role,:perm)"),
                    {"role": tenant.roles[role], "perm": perm},
                )
    runners = [
        _auth(_login_tenant(client, username=sample.accounts[n].username, tenant_id=tenant.tenant_id))
        for n in ("李华", "赵磊")
    ]
    grants = [
        {
            "grantee_type": "employee",
            "grantee_id": str(sample.accounts[n].employee_ids_by_tenant["A"]),
            "access_level": "edit",
        }
        for n in ("李华", "赵磊")
    ]
    api = "/api/v1/tenant/analysis"
    datasets = api + "/datasets"
    canvases = api + "/canvases"
    for headers, can_author in ((admin, True), (runners[0], False)):
        response = client.get(api + "/node-types", headers=headers)
        assert response.status_code == 200, response.text
        specs = {item["type"]: item for item in response.json()["items"]}
        assert specs["python"]["can_add"] is can_author
        assert specs["aggregate"]["can_add"] is True
        assert specs["aggregate"]["config_schema"]["properties"]["groups"]["x-port"] == "main"
        assert specs["dataset"]["inputs"] == []
    binding = {
        "source_id": ds_id,
        "table": "monthly_sales",
        "department_id_column": "dept",
        "employee_no_column": "mapped_no",
        "columns": {"sales_actual": "measure"},
    }
    data = {"name": "部门销售", "definition": {"kind": "external", "external": binding}, "grants": grants}
    conflict = client.post(datasets, headers=admin, json=data)
    assert conflict.json()["code"] == "VALIDATION_FAILED", conflict.text
    del binding["employee_no_column"]
    binding["person_related"] = False
    response = client.post(datasets, headers=admin, json=data)
    assert response.status_code == 200, response.text
    dataset = response.json()["id"]
    root = {"type": "dataset", "id": "root", "config_version": 1, "config": {"dataset_id": dataset}}
    sample_request = {
        "dataset_versions": {dataset: 1},
        "definition": {"schema_version": 2, "nodes": [root], "edges": []},
        "node_id": "root",
        "port": "output",
        "sample_size": 10,
    }
    for runner, expected in zip(runners, [[90000, 125000, 145000], [10000, 60000, 125000]], strict=True):
        sample_result = client.post(api + "/draft/preview", headers=runner, json=sample_request)
        assert sample_result.status_code == 200, sample_result.text
        (sample_node,) = sample_result.json()["nodes"]
        assert list(sample_node["columns"]) == ["sales_actual"]
        assert sorted(row["sales_actual"] for row in sample_node["rows"]) == expected
        limited = client.post(api + "/draft/preview", headers=runner, json={**sample_request, "sample_size": 1})
        assert len(limited.json()["nodes"][0]["rows"]) == 1
    condition = {
        "type": "filter",
        "id": "filtered",
        "config_version": 1,
        "config": {"column": "sales_actual", "parameter": "minimum", "op": "ge"},
    }
    link = {"id": "e", "source": "root", "source_port": "output", "target_port": "main", "ordinal": 0}
    recipe = {
        "name": "销售配方",
        "definition": {"schema_version": 2, "nodes": [root, condition], "edges": [{**link, "target": "filtered"}]},
        "is_recipe": True,
        "parameters": [{"name": "minimum", "kind": "number"}],
    }
    # 额外入口不在所选节点的祖先中，仍须随配方一同重新授权。
    second = client.post(datasets, headers=admin, json={**data, "name": "销售对照"}).json()["id"]
    second_root = {**root, "id": "other", "config": {"dataset_id": second}}
    union = {"type": "union", "id": "combined", "config_version": 1, "config": {}}
    multi = {
        **recipe,
        "definition": {
            "schema_version": 2,
            "nodes": [root, second_root, condition, union],
            "edges": [
                {**link, "target": "filtered"},
                {**link, "id": "one", "source": "filtered", "target": "combined"},
                {**link, "id": "two", "source": "other", "target": "combined", "ordinal": 1},
            ],
        },
    }
    saved_multi = client.post(canvases, headers=admin, json=multi)
    assert saved_multi.status_code == 200, saved_multi.text
    multi_id = saved_multi.json()["id"]
    multi_url = canvases + "/" + multi_id
    share_items = [
        {
            "grantee_type": g["grantee_type"],
            "grantee_id": g["grantee_id"],
            "include_descendants": bool(g.get("include_descendants", False)),
            "can_view": True,
            "can_interact": True,
            "can_run": True,
            "can_edit": g.get("access_level") == "edit",
            "can_export": True,
            "can_reshare": False,
        }
        for g in grants
    ]
    assert (
        client.put(
            f"{api}/internal-shares/canvas/{multi_id}",
            headers=admin,
            json={"expected_version": 1, "items": share_items},
        ).status_code
        == 200
    )
    run_multi = {"version": 2, "parameters": {"minimum": 90000}, "node_id": "combined"}
    response = client.post(multi_url + "/execute", headers=runners[1], json=run_multi)
    assert response.status_code == 200, response.text
    assert sorted(row["sales_actual"] for row in response.json()["nodes"][-1]["rows"]) == [10000, 60000, 125000, 125000]
    assert "_system_department" not in response.text
    assert client.delete(datasets + "/" + second + "?version=1", headers=admin).json()["code"] == "VALIDATION_FAILED"
    with database.begin() as c:
        ids = c.execute(
            text("SELECT dataset_id::text FROM analysis_canvas_datasets WHERE canvas_id=:id"), {"id": multi_id}
        ).scalars()
        assert set(ids) == {dataset, second}
        audit = c.execute(
            text("SELECT detail FROM tenant_audit_events WHERE action='analysis_recipe.execute' AND target_id=:id"),
            {"id": multi_id},
        ).scalar_one()
        assert audit["dataset_ids"] == ",".join(sorted([dataset, second]))
    preview_multi = client.post(
        api + "/draft/preview",
        headers=runners[1],
        json={
            "definition": multi["definition"],
            "parameters": multi["parameters"],
            "dataset_versions": {dataset: 1, second: 1},
            "values": run_multi["parameters"],
            "node_id": "combined",
            "port": "output",
        },
    )
    assert preview_multi.status_code == 200, preview_multi.text
    preview_nodes = preview_multi.json()["nodes"]
    formal_nodes = response.json()["nodes"]
    assert len(preview_nodes) == len(formal_nodes)
    for p_node, f_node in zip(preview_nodes, formal_nodes, strict=True):
        p_ev = p_node.pop("node_evidence")
        f_ev = f_node.pop("node_evidence")
        assert p_ev["execution_mode"] == "sample_preview"
        assert p_ev["is_sample"] is True
        assert f_ev["execution_mode"] == "full"
        assert p_node == f_node
    revoke_other = {**data, "id": second, "version": 1, "grants": []}
    assert client.post(datasets, headers=admin, json=revoke_other).status_code == 200
    assert client.get(multi_url, headers=runners[1]).status_code == 404
    assert multi_id not in client.get(canvases, headers=runners[1]).text
    for action in ["execute", "schema"]:
        assert (
            client.post(
                multi_url + "/" + action, headers=runners[1], json={**run_multi, "node_id": "filtered"}
            ).status_code
            == 403
        )
    assert client.post(canvases, headers=admin, json={**recipe, "id": multi_id, "version": 2}).status_code == 200
    assert client.delete(datasets + "/" + second + "?version=2", headers=admin).status_code == 200
    assert client.delete(multi_url + "?version=3", headers=admin).status_code == 200
    unsafe = client.post(canvases, headers=admin, json={**recipe, "name": "客户 13800138000"})
    assert unsafe.json()["code"] == "VALIDATION_FAILED"
    split = {**condition, "type": "split"}
    split_recipe = {
        **recipe,
        "definition": {"schema_version": 2, "nodes": [root, split], "edges": [{**link, "target": "filtered"}]},
    }
    split_created = client.post(canvases, headers=admin, json=split_recipe)
    assert split_created.status_code == 200, split_created.text
    split_url = canvases + "/" + split_created.json()["id"]
    response = client.post(
        split_url + "/execute",
        headers=admin,
        json={"version": 1, "node_id": "filtered", "parameters": {"minimum": 90000}},
    )
    assert response.status_code == 200, response.text
    upstream, matched, unmatched = response.json()["nodes"]
    assert upstream["node_id"] == "root"
    ports = {r["port"]: [row["sales_actual"] for row in r["rows"]] for r in (matched, unmatched)}
    assert set(ports) == {"matched", "unmatched"}
    assert ports["matched"]
    assert all(value >= 90000 for value in ports["matched"])
    assert ports["unmatched"]
    assert all(value < 90000 for value in ports["unmatched"])
    draft = {
        "dataset_versions": {dataset: 1},
        "definition": split_recipe["definition"],
        "parameters": recipe["parameters"],
        "node_id": "filtered",
        "port": "matched",
        "values": {"minimum": 90000},
    }
    preview_url = "/api/v1/tenant/analysis/draft/preview"
    preview = client.post(preview_url, headers=admin, json=draft)
    assert preview.status_code == 200, preview.text
    preview_split = preview.json()["nodes"]
    assert all(n["node_evidence"]["execution_mode"] == "sample_preview" for n in preview_split)
    assert [{k: v for k, v in n.items() if k != "node_evidence"} for n in preview_split] == [
        {k: v for k, v in n.items() if k != "node_evidence"} for n in (upstream, matched)
    ]
    unmatched_exec = client.post(
        split_url + "/execute",
        headers=admin,
        json={"version": 1, "node_id": "filtered", "port": "unmatched", "parameters": draft["values"]},
    ).json()["nodes"]
    assert all(n["node_evidence"]["execution_mode"] == "full" for n in unmatched_exec)
    assert [{k: v for k, v in n.items() if k != "node_evidence"} for n in unmatched_exec] == [
        {k: v for k, v in n.items() if k != "node_evidence"} for n in (upstream, unmatched)
    ]
    assert client.delete(split_url + "?version=1", headers=admin).status_code == 200
    created = client.post(canvases, headers=admin, json=recipe)
    assert created.status_code == 200, created.text
    created_id = created.json()["id"]
    url = canvases + "/" + created_id
    assert client.get(url, headers=runners[0]).status_code == 404
    shared = client.put(
        f"{api}/internal-shares/canvas/{created_id}",
        headers=admin,
        json={"expected_version": 1, "items": share_items},
    )
    assert shared.status_code == 200, shared.text
    assert client.get(url, headers=admin).json()["share_count"] == len(share_items)
    assert client.get(f"{api}/internal-shares/canvas/{created_id}", headers=admin).json()["items"][0][
        "display_name"
    ] in ("李华", "赵磊")
    request = {"version": 2, "parameters": {"minimum": 90000}, "node_id": "filtered"}
    invalid = client.post(url + "/execute", headers=runners[0], json={**request, "parameters": {"minimum": "错误"}})
    assert invalid.json()["code"] == "VALIDATION_FAILED"
    for runner, expected in zip(runners, [[90000, 125000, 145000], [125000]], strict=True):
        result = client.post(url + "/execute", headers=runner, json=request)
        assert result.status_code == 200, result.text
        assert sorted(r["sales_actual"] for r in result.json()["nodes"][-1]["rows"]) == expected
    code = 'def compute(df): return df.with_columns((pl.col("sales_actual") * 2).alias("twice"))'
    config = {"code": code, "code_source": "ai_draft"}
    python = {"type": "python", "id": "py", "config_version": 1, "config": config}
    body = {
        "id": created.json()["id"],
        "version": 2,
        "name": "计算",
        "definition": {"schema_version": 2, "nodes": [root, python], "edges": [{**link, "target": "py"}]},
    }
    assert client.post(canvases, headers=runners[0], json=body).status_code == 403
    saved = client.post(canvases, headers=admin, json=body)
    assert saved.status_code == 200, saved.text
    assert client.post(canvases, headers=admin, json=body).json()["code"] == "OBJECT_VERSION_CONFLICT"
    assert client.post(url + "/execute", headers=admin, json={"version": 3}).status_code == 403
    pending = {
        "dataset_versions": {dataset: 1},
        "canvas_id": body["id"],
        "version": 3,
        "definition": body["definition"],
        "node_id": "root",
        "port": "output",
    }
    assert client.post(preview_url, headers=admin, json=pending).status_code == 403
    assert client.post(url + "/execute", headers=admin, json={"version": 3, "node_id": "root"}).status_code == 403
    assert (
        client.post(
            preview_url,
            headers=admin,
            json={**pending, "definition": recipe["definition"], "parameters": recipe["parameters"]},
        ).status_code
        == 403
    )
    confirm = url + "/python-nodes/py/confirm"
    stamp = {"version": 3, "code_sha256": digest(code)}
    renamed = {**python, "id": "another", "config": {"code": code, "code_source": "user"}}
    changed = {
        **body,
        "version": 3,
        "definition": {"schema_version": 2, "nodes": [root, renamed], "edges": [{**link, "target": "another"}]},
    }
    assert client.post(canvases, headers=admin, json=changed).json()["code"] == "VALIDATION_FAILED"
    assert client.post(url + "/python-nodes/Invalid/confirm", headers=admin, json=stamp).status_code == 422
    assert client.post(confirm, headers=runners[0], json=stamp).status_code == 403
    assert (
        client.post(confirm, headers=admin, json={**stamp, "code_sha256": "0" * 64}).json()["code"]
        == "VALIDATION_FAILED"
    )
    accepted = client.post(confirm, headers=admin, json=stamp)
    assert accepted.status_code == 200, accepted.text
    with patch("app.modules.analysis.validation.lineage", side_effect=ValueError("无法核对代码输入")):
        rejected = client.post(canvases, headers=admin, json={**body, "version": 4})
        assert rejected.status_code == 422, rejected.text
        assert rejected.json()["code"] == "VALIDATION_FAILED"
        assert rejected.json()["detail"]["issues"][0]["node_id"] == "py"
    changed_input = {
        **pending,
        "version": 4,
        "definition": {
            "schema_version": 2,
            "nodes": [root, {**condition, "config": {"column": "sales_actual", "value": 1}}, python],
            "edges": [{**link, "target": "filtered"}, {**link, "source": "filtered", "id": "second", "target": "py"}],
        },
    }
    assert client.post(preview_url, headers=admin, json=changed_input).status_code == 403
    run = client.post(url + "/execute", headers=runners[1], json={"version": 4, "node_id": "py"})
    assert run.status_code == 200, run.text
    assert sorted(r["twice"] for r in run.json()["nodes"][-1]["rows"]) == [20000, 120000, 250000]
    with database.begin() as c:
        confirmation = c.execute(
            text(
                "SELECT detail FROM tenant_audit_events WHERE action='analysis_canvas.write' "
                "AND detail->>'node_id'='py'"
            )
        ).scalar_one()
        assert confirmation == {"dataset_ids": dataset, "version": 4, "node_id": "py", "sha256": digest(code)}
        log = c.execute(
            text("SELECT detail FROM tenant_audit_events WHERE action='analysis_python.execute'")
        ).scalar_one()
        assert log["sha256"] == digest(code)
        assert "sales_actual" not in str(log)
    revoke = {**data, "version": 1, "id": dataset, "grants": [grants[0]]}
    assert client.post(datasets, headers=admin, json=revoke).status_code == 200
    assert client.post(url + "/execute", headers=runners[1], json={"version": 4}).status_code == 403
    assert client.get(url, headers=runners[1]).status_code == 404
    config["code"] = code.replace("* 2", "* 3")
    body["version"] = 4
    assert client.post(canvases, headers=admin, json=body).status_code == 200
    assert client.post(url + "/execute", headers=admin, json={"version": 5}).status_code == 403
    assert (
        client.put(
            f"{api}/internal-shares/canvas/{created_id}",
            headers=admin,
            json={"expected_version": 5, "items": []},
        ).status_code
        == 200
    )
    assert client.post(url + "/schema", headers=runners[0], json={"version": 6}).status_code == 404
    assert client.delete(url + "?version=6", headers=admin).status_code == 200
    config["code_source"] = "user"
    direct = client.post(canvases, headers=admin, json={"name": "自主编写", "definition": body["definition"]})
    assert direct.status_code == 200, direct.text
    direct_url = canvases + "/" + direct.json()["id"]
    item = client.get(direct_url, headers=admin).json()
    assert item["confirmations"]["py"]["confirmed_code_sha256"] == digest(config["code"])
    assert item["confirmations"]["py"]["version"] == 1
    assert client.post(direct_url + "/execute", headers=admin, json={"version": 1}).status_code == 200
    config["code"] += "\n"
    edited = client.post(canvases, headers=admin, json={**body, "id": item["id"], "version": 1})
    assert edited.status_code == 200, edited.text
    updated = client.get(direct_url, headers=admin).json()
    assert updated["confirmations"] == {}
    assert updated["python_provenance"]["py"]["origin"] == "user"
    assert updated["python_provenance"]["py"]["version"] == 2
    assert client.post(direct_url + "/execute", headers=admin, json={"version": 2}).status_code == 403
    assert client.delete(direct_url + "?version=2", headers=admin).status_code == 200
    assert client.delete(datasets + "/" + dataset + "?version=2", headers=admin).status_code == 200
