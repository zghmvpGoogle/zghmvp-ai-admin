"""第五批 BL-051 / BL-042 / BL-060 真实 PostgreSQL 18 API 端到端集成测试（#415）。

覆盖：
1. BL-051（API/服务层回归）：`clickhouse_http` 与 `remote_file_https` 完整 5 入口
   （新建+改主机凭据重输防护 / test-connection / preview-connection / tables / 外表建集+画布执行），
   全程使用模拟公网 DNS 与本地 MockTransport，零真实外部网络请求；
2. BL-042（隔离进程与锁边界）：真实 PG18 上含 PythonNode 的 `/draft/validate` 与 `/draft/preview`
   经 `RunTracker` 监管成功执行（零只读事务冲突、validate 零正式执行审计）、并发满额返回 429、
   以及 `authorized_dependencies(lock=True)` 使用 `FOR SHARE` 而非排他 `FOR UPDATE`；
3. BL-060（跨项目显式数据集策略 + list_datasets 批查询）：非私有项目成员且非 manage_view 持有跨项目显式策略时，
   私有项目上下文 404、已授权目标上下文可见可运行，且 `GET /datasets` 随数据集数增长保持常数次 SQL 查询（零 N+1）。
"""

from __future__ import annotations

import asyncio
import base64
import json
import secrets
import ssl
import threading
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import httpx2 as httpx
import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine, event, func, select, text
from sqlalchemy.engine import Connection, Engine, make_url
from sqlalchemy.pool import NullPool

from app.auth.permissions import (
    ANALYSIS_CANVAS_EXECUTE,
    ANALYSIS_CANVAS_MANAGE,
    ANALYSIS_CANVAS_READ,
    ANALYSIS_DATASET_MANAGE,
    ANALYSIS_DATASET_READ,
    ANALYSIS_PYTHON_AUTHOR,
    DATA_SOURCE_MANAGE,
    DATA_SOURCE_READ,
)
from app.core.errors import ErrorCode
from app.core.secret_box import generate_encryption_key
from app.core.settings import AppEnv, FileDeliveryMode, Settings
from app.db.tenant.analysis import AnalysisRun
from app.db.tenant.audit import TenantAuditEvent
from app.engine.analytics.plan import digest as python_code_digest
from app.main import create_app
from app.modules.analysis import validation as analysis_validation
from app.modules.data_sources import extended_connectors as ec
from app.tenancy import dispose_all_tenant_engines
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import (
    GOLDEN_ACCOUNT_PASSWORD,
    build_golden_sample,
    cleanup_golden_sample,
)

ANALYSIS = "/api/v1/tenant/analysis"
DATA_SOURCES = "/api/v1/tenant/data-sources"


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "X-Requested-With": "XMLHttpRequest"}


def _login(client: TestClient, *, username: str, tenant_id: str) -> dict[str, str]:
    client.cookies.clear()
    r1 = client.post("/api/v1/session/login", json={"login": username, "password": GOLDEN_ACCOUNT_PASSWORD})
    assert r1.status_code == 200, r1.text
    r2 = client.post(
        "/api/v1/session/tenant",
        headers=_auth(r1.json()["access_token"]),
        json={"tenant_id": tenant_id},
    )
    assert r2.status_code == 200, r2.text
    return _auth(str(r2.json()["access_token"]))


def _grant_employee_role_perms(tenant_db_url: str, emp_id: UUID, perms: tuple[str, ...]) -> None:
    eng = create_engine(tenant_db_url, poolclass=NullPool)
    try:
        with eng.begin() as conn:
            role_ids = (
                conn.execute(
                    text("SELECT DISTINCT role_id FROM employee_role_assignments WHERE employee_id = :eid"),
                    {"eid": emp_id},
                )
                .scalars()
                .all()
            )
            assert role_ids, f"员工 {emp_id} 缺少角色绑定"
            for rid in role_ids:
                for perm in perms:
                    conn.execute(
                        text(
                            "INSERT INTO role_permissions (role_id, permission_code) "
                            "VALUES (:rid, :perm) ON CONFLICT DO NOTHING"
                        ),
                        {"rid": rid, "perm": perm},
                    )
    finally:
        eng.dispose()


def _resolve_employee_id(tenant_db_url: str, account_id: UUID) -> UUID:
    eng = create_engine(tenant_db_url, poolclass=NullPool)
    try:
        with eng.connect() as conn:
            emp_id = conn.execute(
                text("SELECT id FROM employees WHERE account_id = :aid"),
                {"aid": account_id},
            ).scalar_one()
            return UUID(str(emp_id))
    finally:
        eng.dispose()


@contextmanager
def _capture_tenant_sql(database_name: str) -> Generator[list[str]]:
    """记录落到指定租户库的实际 SQL 语句与条数。"""
    statements: list[str] = []

    def _on_before_execute(conn: Connection, _cursor: object, statement: str, *_args: object) -> None:
        if getattr(conn.engine.url, "database", None) == database_name:
            statements.append(statement)

    event.listen(Engine, "before_cursor_execute", _on_before_execute)
    try:
        yield statements
    finally:
        event.remove(Engine, "before_cursor_execute", _on_before_execute)


# ---------------------------------------------------------------------------
# 1. BL-051：clickhouse_http 与 remote_file_https 五入口完整 API 回归（零真实外网）
# ---------------------------------------------------------------------------


def test_bl051_clickhouse_and_remote_file_https_five_entry_api_regression(
    platform_admin_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """用模拟公网 DNS + MockTransport 穿透完整 HTTP 路由、守卫、词法校验、解析器与画布执行（零真实外部连接）。"""
    storage_root = tmp_path / "batch5_bl051"
    storage_root.mkdir()

    def _mock_dns(host: str, port: int, *_args: object, **_kwargs: object) -> list[tuple[object, ...]]:
        if host in {"ch.example.test", "files.example.test"}:
            return [(2, 1, 6, "", ("93.184.216.34", port))]
        raise OSError(f"意外的外部 DNS 解析请求：{host}")

    seen_requests: list[tuple[str, str]] = []

    def _mock_http_handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append((request.method, str(request.url)))
        host = (request.url.host or "").lower()
        if host == "ch.example.test":
            qs = parse_qs(urlsplit(str(request.url)).query)
            sql = (qs.get("query") or [""])[0]
            upper = sql.upper()
            assert "FORMAT JSONEACHROW" in upper, sql
            if "SELECT VERSION()" in upper or "SELECT 1" in upper:
                return httpx.Response(200, text=json.dumps({"server_version": "24.8.1.1"}) + "\n")
            if "INFORMATION_SCHEMA.COLUMNS" in upper:
                # 含 ClickHouse 合法反引号保留字列名 `set`
                rows = [
                    {
                        "table_name": "orders",
                        "column_name": "region",
                        "data_type": "String",
                        "is_nullable": "NO",
                        "ordinal_position": 1,
                    },
                    {
                        "table_name": "orders",
                        "column_name": "set",
                        "data_type": "String",
                        "is_nullable": "NO",
                        "ordinal_position": 2,
                    },
                    {
                        "table_name": "orders",
                        "column_name": "revenue",
                        "data_type": "Float64",
                        "is_nullable": "NO",
                        "ordinal_position": 3,
                    },
                ]
                return httpx.Response(200, text="\n".join(json.dumps(r) for r in rows) + "\n")
            if "FROM" in upper and "ORDERS" in upper:
                # 验证反引号保留字列名 `set` 与只读 SELECT 均可穿透词法校验
                data_rows = [
                    {"region": "华东", "set": "A组", "revenue": 150.0},
                    {"region": "华东", "set": "B组", "revenue": 250.0},
                    {"region": "华南", "set": "A组", "revenue": 100.0},
                ]
                return httpx.Response(200, text="\n".join(json.dumps(r, ensure_ascii=False) for r in data_rows) + "\n")
            return httpx.Response(400, text=f"unexpected clickhouse query: {sql}")

        if host == "files.example.test":
            csv_payload = "city,sales\n上海,300\n广州,180\n上海,120\n"
            return httpx.Response(200, content=csv_payload.encode("utf-8"), headers={"Content-Type": "text/csv"})

        raise AssertionError(f"禁止访问未模拟的外部主机：{host}")

    orig_transport_cls = ec._ReadonlyHttpsGuardTransport
    mock_inner = httpx.MockTransport(_mock_http_handler)

    class _MockGuardedTransport(orig_transport_cls):
        def __init__(
            self,
            *,
            expected_host: str,
            expected_port: int,
            pinned_ips: tuple[str, ...],
            dns_resolver: ec.DnsResolver | None = None,
            inner: httpx.BaseTransport | None = None,
            ssl_context: ssl.SSLContext | None = None,
        ) -> None:
            _ = inner
            super().__init__(
                expected_host=expected_host,
                expected_port=expected_port,
                pinned_ips=pinned_ips,
                dns_resolver=dns_resolver or (lambda _h, _p: ["93.184.216.34"]),
                inner=mock_inner,
                ssl_context=ssl_context,
            )

    monkeypatch.setattr(ec.socket, "getaddrinfo", _mock_dns)
    monkeypatch.setattr(ec, "_ReadonlyHttpsGuardTransport", _MockGuardedTransport)

    with temporary_platform_database(platform_admin_url) as (_db_name, platform_url):
        sample = asyncio.run(build_golden_sample(platform_url))
        tenant_a = sample.tenants["A"]
        tenant_db_url = (
            make_url(platform_url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
        )
        admin_emp = _resolve_employee_id(tenant_db_url, tenant_a.initial_admin_account_id)
        _grant_employee_role_perms(
            tenant_db_url,
            admin_emp,
            (
                DATA_SOURCE_READ,
                DATA_SOURCE_MANAGE,
                ANALYSIS_DATASET_READ,
                ANALYSIS_DATASET_MANAGE,
                ANALYSIS_CANVAS_READ,
                ANALYSIS_CANVAS_EXECUTE,
                ANALYSIS_CANVAS_MANAGE,
            ),
        )

        settings = Settings(
            app_env=AppEnv.TEST,
            platform_database_url=SecretStr(platform_url),
            migration_database_url=SecretStr(platform_url),
            token_signing_key=SecretStr(secrets.token_hex(32)),
            config_encryption_key=SecretStr(generate_encryption_key()),
            file_storage_root=storage_root,
            file_delivery_mode=FileDeliveryMode.DIRECT,
        )
        app = create_app(settings=settings)

        try:
            with TestClient(app) as client:
                admin_h = _login(client, username=tenant_a.initial_admin_username, tenant_id=str(tenant_a.tenant_id))

                # ---------- A. ClickHouse HTTP 五入口回归 ----------
                ch_create = client.post(
                    DATA_SOURCES,
                    headers=admin_h,
                    json={
                        "code": "ch_orders_ro",
                        "name": "ClickHouse订单库",
                        "db_kind": "clickhouse_http",
                        "host": "ch.example.test",
                        "port": 8443,
                        "database_name": "analytics",
                        "schema_name": "analytics",
                        "username": "ro_ch",
                        "password": "ch_secret_password_99",
                        "ssl_mode": "require",
                        "allowed_tables": ["orders"],
                        "connector_config": {"endpoint_path": "/", "auth_header_mode": "basic"},
                    },
                )
                assert ch_create.status_code == 201, ch_create.text
                ch_ds_id = str(ch_create.json()["id"])

                # 改 host 不重输密码必须被凭据防窃取守卫拦截（422 password_required_on_target_change）
                ch_host_block = client.patch(
                    f"{DATA_SOURCES}/{ch_ds_id}",
                    headers=admin_h,
                    json={
                        "expected_version": 1,
                        "name": "ClickHouse订单库",
                        "host": "evil.example.test",
                        "port": 8443,
                        "database_name": "analytics",
                        "schema_name": "analytics",
                        "username": "ro_ch",
                        "ssl_mode": "require",
                        "allowed_tables": ["orders"],
                        "connector_config": {"endpoint_path": "/", "auth_header_mode": "basic"},
                    },
                )
                assert ch_host_block.status_code == 422, ch_host_block.text
                assert ch_host_block.json()["detail"]["fields"][0]["code"] == "password_required_on_target_change"

                # 正常改名（200，不改 host/endpoint/auth 可省略密码保留原密文）
                ch_upd = client.patch(
                    f"{DATA_SOURCES}/{ch_ds_id}",
                    headers=admin_h,
                    json={
                        "expected_version": 1,
                        "name": "ClickHouse订单只读库",
                        "host": "ch.example.test",
                        "port": 8443,
                        "database_name": "analytics",
                        "schema_name": "analytics",
                        "username": "ro_ch",
                        "ssl_mode": "require",
                        "allowed_tables": ["orders"],
                        "connector_config": {"endpoint_path": "/", "auth_header_mode": "basic"},
                    },
                )
                assert ch_upd.status_code == 200, ch_upd.text

                # preview-connection & test-connection
                ch_prev = client.post(
                    f"{DATA_SOURCES}/preview-connection",
                    headers=admin_h,
                    json={
                        "db_kind": "clickhouse_http",
                        "host": "ch.example.test",
                        "port": 8443,
                        "database_name": "analytics",
                        "schema_name": "analytics",
                        "username": "ro_ch",
                        "password": "ch_secret_password_99",
                        "ssl_mode": "require",
                        "connector_config": {"endpoint_path": "/", "auth_header_mode": "basic"},
                    },
                )
                assert ch_prev.status_code == 200, ch_prev.text
                assert ch_prev.json()["ok"] is True

                ch_test = client.post(f"{DATA_SOURCES}/{ch_ds_id}/test-connection", headers=admin_h)
                assert ch_test.status_code == 200, ch_test.text
                assert ch_test.json()["ok"] is True

                # tables 元数据探测（含反引号保留字列 set）
                ch_tables = client.get(f"{DATA_SOURCES}/{ch_ds_id}/tables", headers=admin_h)
                assert ch_tables.status_code == 200, ch_tables.text
                ch_cols = [c["column_name"] for c in ch_tables.json()["tables"][0]["columns"]]
                assert ch_cols == ["region", "set", "revenue"]

                # 外表建集 + 画布聚合执行
                ch_dataset_r = client.post(
                    f"{ANALYSIS}/datasets",
                    headers=admin_h,
                    json={
                        "name": "CH订单数据集",
                        "definition": {
                            "kind": "external",
                            "external": {
                                "source_id": ch_ds_id,
                                "table": "orders",
                                "person_related": False,
                                "columns": {"region": "dimension", "set": "dimension", "revenue": "measure"},
                            },
                        },
                        "grants": [{"grantee_type": "employee", "grantee_id": str(admin_emp), "access_level": "edit"}],
                    },
                )
                assert ch_dataset_r.status_code == 200, ch_dataset_r.text
                ch_dataset_id = str(ch_dataset_r.json()["id"])
                ch_pol = client.put(
                    f"{ANALYSIS}/datasets/{ch_dataset_id}/policies",
                    headers=admin_h,
                    json={
                        "version": 1,
                        "policies": [
                            {
                                "project_id": None,
                                "grantee_type": "employee",
                                "grantee_id": str(admin_emp),
                                "effect": "allow",
                                "row_scope_mode": "all_rows",
                                "row_scope_config": {},
                                "field_policies": {},
                                "allowed_operations": ["read", "run", "export"],
                                "model_access_level": "none",
                            }
                        ],
                    },
                )
                assert ch_pol.status_code == 200, ch_pol.text

                ch_canvas_r = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=admin_h,
                    json={
                        "name": "CH聚合画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "src",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": ch_dataset_id},
                                },
                                {
                                    "id": "agg",
                                    "type": "aggregate",
                                    "config_version": 1,
                                    "config": {
                                        "groups": ["region"],
                                        "measures": [{"op": "sum", "column": "revenue", "alias": "rev_sum"}],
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
                assert ch_canvas_r.status_code == 200, ch_canvas_r.text
                ch_exec = client.post(
                    f"{ANALYSIS}/canvases/{ch_canvas_r.json()['id']}/execute",
                    headers=admin_h,
                    json={"version": 1},
                )
                assert ch_exec.status_code == 200, ch_exec.text
                ch_rows = {r["region"]: r["rev_sum"] for r in ch_exec.json()["nodes"][-1]["rows"]}
                assert ch_rows == {"华东": 400.0, "华南": 100.0}

                # ---------- B. Remote File HTTPS 五入口回归 ----------
                rf_create = client.post(
                    DATA_SOURCES,
                    headers=admin_h,
                    json={
                        "code": "remote_csv_ro",
                        "name": "远程HTTPS文件源",
                        "db_kind": "remote_file_https",
                        "host": "files.example.test",
                        "port": 443,
                        "database_name": "files",
                        "schema_name": "public",
                        "username": "ro_file",
                        "password": "file_secret_token_99",
                        "ssl_mode": "require",
                        "allowed_tables": ["monthly_sales"],
                        "connector_config": {
                            "endpoint_path": "/data",
                            "auth_header_mode": "bearer",
                            "file_format": "csv",
                        },
                    },
                )
                assert rf_create.status_code == 201, rf_create.text
                rf_ds_id = str(rf_create.json()["id"])

                rf_host_block = client.patch(
                    f"{DATA_SOURCES}/{rf_ds_id}",
                    headers=admin_h,
                    json={
                        "expected_version": 1,
                        "name": "远程HTTPS文件源",
                        "host": "evil2.example.test",
                        "port": 443,
                        "database_name": "files",
                        "schema_name": "public",
                        "username": "ro_file",
                        "ssl_mode": "require",
                        "allowed_tables": ["monthly_sales"],
                        "connector_config": {
                            "endpoint_path": "/data",
                            "auth_header_mode": "bearer",
                            "file_format": "csv",
                        },
                    },
                )
                assert rf_host_block.status_code == 422, rf_host_block.text
                assert rf_host_block.json()["detail"]["fields"][0]["code"] == "password_required_on_target_change"

                rf_prev = client.post(
                    f"{DATA_SOURCES}/preview-connection",
                    headers=admin_h,
                    json={
                        "db_kind": "remote_file_https",
                        "host": "files.example.test",
                        "port": 443,
                        "database_name": "files",
                        "schema_name": "public",
                        "username": "ro_file",
                        "password": "file_secret_token_99",
                        "ssl_mode": "require",
                        "allowed_tables": ["monthly_sales"],
                        "connector_config": {
                            "endpoint_path": "/data",
                            "auth_header_mode": "bearer",
                            "file_format": "csv",
                        },
                    },
                )
                assert rf_prev.status_code == 200, rf_prev.text
                assert rf_prev.json()["ok"] is True

                rf_test = client.post(f"{DATA_SOURCES}/{rf_ds_id}/test-connection", headers=admin_h)
                assert rf_test.status_code == 200, rf_test.text
                assert rf_test.json()["ok"] is True

                rf_tables = client.get(f"{DATA_SOURCES}/{rf_ds_id}/tables", headers=admin_h)
                assert rf_tables.status_code == 200, rf_tables.text
                assert [c["column_name"] for c in rf_tables.json()["tables"][0]["columns"]] == ["city", "sales"]

                rf_dataset_r = client.post(
                    f"{ANALYSIS}/datasets",
                    headers=admin_h,
                    json={
                        "name": "远程CSV销售集",
                        "definition": {
                            "kind": "external",
                            "external": {
                                "source_id": rf_ds_id,
                                "table": "monthly_sales",
                                "person_related": False,
                                "columns": {"city": "dimension", "sales": "measure"},
                            },
                        },
                        "grants": [{"grantee_type": "employee", "grantee_id": str(admin_emp), "access_level": "edit"}],
                    },
                )
                assert rf_dataset_r.status_code == 200, rf_dataset_r.text
                rf_dataset_id = str(rf_dataset_r.json()["id"])
                rf_pol = client.put(
                    f"{ANALYSIS}/datasets/{rf_dataset_id}/policies",
                    headers=admin_h,
                    json={
                        "version": 1,
                        "policies": [
                            {
                                "project_id": None,
                                "grantee_type": "employee",
                                "grantee_id": str(admin_emp),
                                "effect": "allow",
                                "row_scope_mode": "all_rows",
                                "row_scope_config": {},
                                "field_policies": {},
                                "allowed_operations": ["read", "run", "export"],
                                "model_access_level": "none",
                            }
                        ],
                    },
                )
                assert rf_pol.status_code == 200, rf_pol.text

                rf_canvas_r = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=admin_h,
                    json={
                        "name": "远程CSV聚合画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "src",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": rf_dataset_id},
                                },
                                {
                                    "id": "agg",
                                    "type": "aggregate",
                                    "config_version": 1,
                                    "config": {
                                        "groups": ["city"],
                                        "measures": [{"op": "sum", "column": "sales", "alias": "city_sales"}],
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
                assert rf_canvas_r.status_code == 200, rf_canvas_r.text
                rf_exec = client.post(
                    f"{ANALYSIS}/canvases/{rf_canvas_r.json()['id']}/execute",
                    headers=admin_h,
                    json={"version": 1},
                )
                assert rf_exec.status_code == 200, rf_exec.text
                rf_rows = {r["city"]: r["city_sales"] for r in rf_exec.json()["nodes"][-1]["rows"]}
                assert rf_rows == {"上海": 420, "广州": 180}

                # 验证全部底层请求均为 GET 只读
                assert seen_requests
                assert all(method == "GET" for method, _url in seen_requests)
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


# ---------------------------------------------------------------------------
# 2. BL-042：真实 PG18 Python /draft/validate & /draft/preview + RunTracker 并发 + FOR SHARE
# ---------------------------------------------------------------------------


def test_bl042_python_draft_validate_and_preview_run_tracker_and_for_share_real_pg18(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """真实 PG18 验证 Python /draft/validate 零只读事务冲突、零正式执行审计、并发 429 与 FOR SHARE 锁。"""
    storage_root = tmp_path / "batch5_bl042"
    storage_root.mkdir()

    with temporary_platform_database(platform_admin_url) as (_db_name, platform_url):
        sample = asyncio.run(build_golden_sample(platform_url))
        tenant_a = sample.tenants["A"]
        tenant_db_url = (
            make_url(platform_url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
        )
        admin_emp = _resolve_employee_id(tenant_db_url, tenant_a.initial_admin_account_id)
        admin_acct = tenant_a.initial_admin_account_id
        _grant_employee_role_perms(
            tenant_db_url,
            admin_emp,
            (
                ANALYSIS_DATASET_READ,
                ANALYSIS_DATASET_MANAGE,
                ANALYSIS_CANVAS_READ,
                ANALYSIS_CANVAS_EXECUTE,
                ANALYSIS_CANVAS_MANAGE,
                ANALYSIS_PYTHON_AUTHOR,
            ),
        )

        settings = Settings(
            app_env=AppEnv.TEST,
            platform_database_url=SecretStr(platform_url),
            migration_database_url=SecretStr(platform_url),
            token_signing_key=SecretStr(secrets.token_hex(32)),
            config_encryption_key=SecretStr(generate_encryption_key()),
            file_storage_root=storage_root,
            file_delivery_mode=FileDeliveryMode.DIRECT,
        )
        app = create_app(settings=settings)

        try:
            with TestClient(app) as client:
                admin_h = _login(client, username=tenant_a.initial_admin_username, tenant_id=str(tenant_a.tenant_id))

                ds_r = client.post(
                    f"{ANALYSIS}/datasets/file",
                    headers=admin_h,
                    json={
                        "name": "Python校验表",
                        "original_filename": "py.csv",
                        "batch_label": "批次 1",
                        "xlsx": base64.b64encode(b"item,amount\na,10\nb,25\n").decode("ascii"),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": [
                            {"index": 1, "name": "item", "kind": "dimension"},
                            {"index": 2, "name": "amount", "kind": "measure"},
                        ],
                        "policies": [
                            {
                                "project_id": None,
                                "grantee_type": "employee",
                                "grantee_id": str(admin_emp),
                                "effect": "allow",
                                "row_scope_mode": "all_rows",
                                "row_scope_config": {},
                                "field_policies": {},
                                "allowed_operations": ["read", "run", "code", "export"],
                                "model_access_level": "summary",
                            }
                        ],
                    },
                )
                assert ds_r.status_code == 200, ds_r.text
                ds_id = str(ds_r.json()["id"])

                py_code = 'def compute(df): return df.with_columns((pl.col("amount") * 2).alias("doubled"))'
                py_def = {
                    "schema_version": 2,
                    "nodes": [
                        {"id": "src", "type": "dataset", "config_version": 1, "config": {"dataset_id": ds_id}},
                        {
                            "id": "py",
                            "type": "python",
                            "config_version": 1,
                            "config": {"code": py_code, "code_source": "user"},
                        },
                    ],
                    "edges": [
                        {
                            "id": "e1",
                            "source": "src",
                            "source_port": "output",
                            "target": "py",
                            "target_port": "main",
                            "ordinal": 0,
                        }
                    ],
                }

                # 1. /draft/validate 含 PythonNode：真实 PG18 不撞 ReadOnlySqlTransaction，且零正式执行审计
                val_r = client.post(
                    f"{ANALYSIS}/draft/validate",
                    headers=admin_h,
                    json={"dataset_versions": {ds_id: 1}, "definition": py_def},
                )
                assert val_r.status_code == 200, val_r.text
                val_body = val_r.json()
                assert val_body["issues"] == []
                py_schema_node = next(n for n in val_body["nodes"] if n["node_id"] == "py" and n["port"] == "output")
                assert "doubled" in py_schema_node["columns"]

                eng = create_engine(tenant_db_url, poolclass=NullPool)
                try:
                    with eng.connect() as conn:
                        exec_audits = int(
                            conn.execute(
                                select(func.count(TenantAuditEvent.id)).where(
                                    TenantAuditEvent.action.in_(["analysis_canvas.execute", "analysis_recipe.execute"])
                                )
                            ).scalar_one()
                        )
                        assert exec_audits == 0, "草稿结构校验不得写入正式画布执行审计"
                finally:
                    eng.dispose()

                # 2. 保存画布（触发 authorized_dependencies(lock=True)）验证使用 FOR SHARE 而非排他 FOR UPDATE，
                #    并确认 Python 代码摘要后执行 /draft/preview：真实 PG18 返回精确计算值
                with _capture_tenant_sql(tenant_a.database_name) as captured_sql:
                    save_r = client.post(
                        f"{ANALYSIS}/canvases",
                        headers=admin_h,
                        json={"name": "FOR_SHARE校验画布", "definition": py_def},
                    )
                assert save_r.status_code == 200, save_r.text
                ds_lock_sql = [s for s in captured_sql if "analysis_datasets" in s and "FOR " in s.upper()]
                assert ds_lock_sql, "保存画布应锁定依赖数据集行"
                assert all("FOR SHARE" in s.upper() for s in ds_lock_sql), ds_lock_sql
                assert all("FOR UPDATE" not in s.upper() for s in ds_lock_sql), ds_lock_sql
                assert callable(analysis_validation.authorized_dependencies)

                # 2b. 双线程并发保存引用同一数据集的画布（FOR SHARE 共享锁允许并发通过且零死锁）
                save_barrier = threading.Barrier(2)
                save_statuses: list[int] = []
                save_lock = threading.Lock()

                def _concurrent_save(idx: int) -> None:
                    with TestClient(app) as c_thr:
                        h_thr = _login(
                            c_thr,
                            username=tenant_a.initial_admin_username,
                            tenant_id=str(tenant_a.tenant_id),
                        )
                        save_barrier.wait(timeout=10)
                        r_thr = c_thr.post(
                            f"{ANALYSIS}/canvases",
                            headers=h_thr,
                            json={"name": f"并发FOR_SHARE画布_{idx}", "definition": py_def},
                        )
                        with save_lock:
                            save_statuses.append(r_thr.status_code)

                st1 = threading.Thread(target=_concurrent_save, args=(1,))
                st2 = threading.Thread(target=_concurrent_save, args=(2,))
                st1.start()
                st2.start()
                st1.join(timeout=20)
                st2.join(timeout=20)
                assert save_statuses == [200, 200], f"FOR SHARE 并发保存同数据集画布应双成功：{save_statuses}"

                py_cv_id = str(save_r.json()["id"])
                py_cv_ver = int(save_r.json()["version"])
                confirm_r = client.post(
                    f"{ANALYSIS}/canvases/{py_cv_id}/python-nodes/py/confirm",
                    headers=admin_h,
                    json={"version": py_cv_ver, "code_sha256": python_code_digest(py_code)},
                )
                assert confirm_r.status_code == 200, confirm_r.text
                py_cv_ver = int(confirm_r.json()["version"])

                prev_r = client.post(
                    f"{ANALYSIS}/draft/preview",
                    headers=admin_h,
                    json={
                        "canvas_id": py_cv_id,
                        "version": py_cv_ver,
                        "dataset_versions": {ds_id: 1},
                        "definition": py_def,
                        "node_id": "py",
                        "port": "output",
                    },
                )
                assert prev_r.status_code == 200, prev_r.text
                rows = prev_r.json()["nodes"][-1]["rows"]
                assert sorted(r["doubled"] for r in rows) == [20, 50]

                # 3. 占满 per_user 并发名额 -> /draft/validate 含 PythonNode 必须返回 429 ANALYSIS_USER_BUSY
                eng2 = create_engine(tenant_db_url, poolclass=NullPool)
                now = datetime.now(UTC)
                injected_ids: list[UUID] = []
                try:
                    with eng2.begin() as conn:
                        for _ in range(10):
                            rid = uuid4()
                            injected_ids.append(rid)
                            conn.execute(
                                sa.insert(AnalysisRun).values(
                                    id=rid,
                                    account_id=admin_acct,
                                    employee_id=admin_emp,
                                    active=True,
                                    cancel_requested=False,
                                    progress={},
                                    expires_at=now + timedelta(minutes=5),
                                )
                            )
                    busy_r = client.post(
                        f"{ANALYSIS}/draft/validate",
                        headers=admin_h,
                        json={"dataset_versions": {ds_id: 1}, "definition": py_def},
                    )
                    assert busy_r.status_code == 429, busy_r.text
                    assert busy_r.json()["code"] == ErrorCode.ANALYSIS_USER_BUSY
                finally:
                    with eng2.begin() as conn:
                        conn.execute(sa.delete(AnalysisRun).where(AnalysisRun.id.in_(injected_ids)))
                    eng2.dispose()
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


# ---------------------------------------------------------------------------
# 3. BL-060：跨项目显式数据集授权边界 + list_datasets 批查询常数次 SQL
# ---------------------------------------------------------------------------


def test_bl060_cross_project_explicit_dataset_policy_and_list_datasets_batch_query_count(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """非私有项目成员且非 manage_view 的跨项目显式数据集授权边界与 list_datasets 零 N+1 校验。"""
    storage_root = tmp_path / "batch5_bl060"
    storage_root.mkdir()

    with temporary_platform_database(platform_admin_url) as (_db_name, platform_url):
        sample = asyncio.run(build_golden_sample(platform_url))
        tenant_a = sample.tenants["A"]
        tenant_db_url = (
            make_url(platform_url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
        )
        admin_emp = _resolve_employee_id(tenant_db_url, tenant_a.initial_admin_account_id)
        wang_emp = sample.accounts["王芳"].employee_ids_by_tenant["A"]

        # 王芳仅持普通分析读/执行权，无 manage_view（不授 ANALYSIS_DATASET_MANAGE）
        _grant_employee_role_perms(
            tenant_db_url,
            wang_emp,
            (ANALYSIS_DATASET_READ, ANALYSIS_CANVAS_READ, ANALYSIS_CANVAS_EXECUTE, ANALYSIS_CANVAS_MANAGE),
        )

        settings = Settings(
            app_env=AppEnv.TEST,
            platform_database_url=SecretStr(platform_url),
            migration_database_url=SecretStr(platform_url),
            token_signing_key=SecretStr(secrets.token_hex(32)),
            config_encryption_key=SecretStr(generate_encryption_key()),
            file_storage_root=storage_root,
            file_delivery_mode=FileDeliveryMode.DIRECT,
        )
        app = create_app(settings=settings)

        try:
            with TestClient(app) as client:
                admin_h = _login(client, username=tenant_a.initial_admin_username, tenant_id=str(tenant_a.tenant_id))
                wang_h = _login(client, username=sample.accounts["王芳"].username, tenant_id=str(tenant_a.tenant_id))

                # 创建私有项目 P（仅管理员为成员，王芳不是成员）
                priv_proj = client.post(
                    f"{ANALYSIS}/projects",
                    headers=admin_h,
                    json={"name": "管理员私有项目", "members": []},
                )
                assert priv_proj.status_code == 200, priv_proj.text
                priv_proj_id = str(priv_proj.json()["id"])

                # 创建王芳自己的目标项目 Q
                wang_proj = client.post(
                    f"{ANALYSIS}/projects",
                    headers=admin_h,
                    json={
                        "name": "王芳目标项目Q",
                        "members": [{"grantee_type": "employee", "grantee_id": str(wang_emp), "role": "editor"}],
                    },
                )
                assert wang_proj.status_code == 200, wang_proj.text
                wang_proj_id = str(wang_proj.json()["id"])

                def _seed_ds(idx: int, *, cross_grant_to_wang: bool) -> str:
                    pols: list[dict[str, object]] = [
                        {
                            "project_id": priv_proj_id,
                            "grantee_type": "employee",
                            "grantee_id": str(admin_emp),
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "row_scope_config": {},
                            "field_policies": {},
                            "allowed_operations": ["read", "run", "export"],
                            "model_access_level": "summary",
                        }
                    ]
                    if cross_grant_to_wang:
                        pols.append(
                            {
                                "project_id": wang_proj_id,
                                "grantee_type": "employee",
                                "grantee_id": str(wang_emp),
                                "effect": "allow",
                                "row_scope_mode": "all_rows",
                                "row_scope_config": {},
                                "field_policies": {},
                                "allowed_operations": ["read", "run"],
                                "model_access_level": "none",
                            }
                        )
                    r = client.post(
                        f"{ANALYSIS}/datasets/file",
                        headers=admin_h,
                        json={
                            "name": f"私有项目数据集{idx}",
                            "project_id": priv_proj_id,
                            "original_filename": f"p{idx}.csv",
                            "batch_label": "批次 1",
                            "xlsx": base64.b64encode(f"k,v\na,{idx + 1}\n".encode()).decode("ascii"),
                            "sheet": "CSV",
                            "file_format": "csv",
                            "selected_columns": [
                                {"index": 1, "name": "k", "kind": "dimension"},
                                {"index": 2, "name": "v", "kind": "measure"},
                            ],
                            "policies": pols,
                        },
                    )
                    assert r.status_code == 200, r.text
                    return str(r.json()["id"])

                # 基线阶段：2 个数据集（1 个跨项目显式授给项目 Q 的王芳，1 个不授）
                ds_cross_id = _seed_ds(0, cross_grant_to_wang=True)
                ds_priv_only_id = _seed_ds(1, cross_grant_to_wang=False)

                # 非项目成员王芳：
                # 1) 查询私有项目 P -> 404
                assert (
                    client.get(f"{ANALYSIS}/datasets", headers=wang_h, params={"project_id": priv_proj_id}).status_code
                    == 404
                )
                # 2) manage_view=true -> 403（王芳无 ANALYSIS_DATASET_MANAGE）
                assert (
                    client.get(f"{ANALYSIS}/datasets", headers=wang_h, params={"manage_view": True}).status_code == 403
                )
                # 3) 查询已授权目标项目 Q -> 仅可见 ds_cross_id，不可见 ds_priv_only_id
                q_resp = client.get(f"{ANALYSIS}/datasets", headers=wang_h, params={"project_id": wang_proj_id})
                assert q_resp.status_code == 200, q_resp.text
                q_items = q_resp.json()["items"]
                q_ids = {item["id"] for item in q_items}
                assert ds_cross_id in q_ids
                assert ds_priv_only_id not in q_ids

                # 在项目 Q 内基于跨项目显式授权数据集建画布并执行成功（200）
                wang_cv = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=wang_h,
                    json={
                        "name": "跨项目消费画布",
                        "project_id": wang_proj_id,
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "src",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": ds_cross_id},
                                }
                            ],
                            "edges": [],
                        },
                    },
                )
                assert wang_cv.status_code == 200, wang_cv.text
                wang_exec = client.post(
                    f"{ANALYSIS}/canvases/{wang_cv.json()['id']}/execute",
                    headers=wang_h,
                    json={"version": 1},
                )
                assert wang_exec.status_code == 200, wang_exec.text
                assert wang_exec.json()["nodes"][0]["rows"] == [{"k": "a", "v": 1}]

                # 无 project_id 上下文时不泄露私有项目数据集
                standalone_r = client.get(f"{ANALYSIS}/datasets", headers=wang_h)
                assert standalone_r.status_code == 200
                assert standalone_r.json()["items"] == []

                # 预热 + 统计 2 个数据集时 GET /datasets?project_id=wang_proj_id 的 SQL 查询次数
                assert (
                    client.get(f"{ANALYSIS}/datasets", headers=wang_h, params={"project_id": wang_proj_id}).status_code
                    == 200
                )
                with _capture_tenant_sql(tenant_a.database_name) as sql_small:
                    r_small = client.get(f"{ANALYSIS}/datasets", headers=wang_h, params={"project_id": wang_proj_id})
                assert r_small.status_code == 200

                # 扩容至 10 个数据集（新增 8 个跨项目授权数据集），SQL 次数不得随数量线性膨胀（零 N+1）
                for idx in range(2, 10):
                    _seed_ds(idx, cross_grant_to_wang=True)

                with _capture_tenant_sql(tenant_a.database_name) as sql_large:
                    r_large = client.get(f"{ANALYSIS}/datasets", headers=wang_h, params={"project_id": wang_proj_id})
                assert r_large.status_code == 200
                assert len(r_large.json()["items"]) >= 9
                assert len(sql_large) - len(sql_small) <= 1, (
                    f"list_datasets 存在 N+1 查询退化：2 个数据集 {len(sql_small)} 条 SQL，"
                    f"10 个数据集 {len(sql_large)} 条 SQL"
                )
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))
