"""第三阶段扩展只读连接器安全护栏与有界自主探索/主动洞察/预算看板综合测试（P3-04 / #351）。

覆盖范围：
1. 离线扩展只读连接器安全与功能：
   - SSRF 纵深拦截矩阵（http/file/ftp/内嵌凭据/localhost/127.0.0.1/10.x/172.16.x/192.168.x/169.254.169.254/
     100.64.0.1/::1/::ffff:127.0.0.1/十进制十六进制混淆/DNS 解析到内网 IP/302 重定向/超字节上限/脱敏不泄密）；
   - ClickHouse 严格只读 SQL 拦截（分号多语句、注释、INSERT/UPDATE/DELETE/ALTER/DROP/CREATE/TRUNCATE/SYSTEM/
     ATTACH/DETACH/GRANT/REVOKE/KILL/SET/SETTINGS/OPTIMIZE/外部表函数）与 readonly=1 参数强制；
   - connector_config 非密白名单校验（拒绝 token/password/authorization/secret/api_key/cookie 及未知字段）；
   - http_json、clickhouse_http、remote_file_https（CSV 与 Parquet）探测、表结构探测与纯内存取数；
2. 真实 PostgreSQL 18 自主探索、可关闭主动洞察、预算看板与审计闭环：
   - 独立工作副本（正式画布全程零变更）-> 步进 -> 暂停/恢复/停止 -> 确定性单步 Undo -> 仅写入个人草稿；
   - 步数上限与令牌预算耗尽硬阻断并持久化 budget_exhausted（撤销不退还预算）；
   - 四档模型访问上限交集（none 阻断、涉人来源上限锁定 schema）与认识论五类标注校验；
   - 租户关闭主动洞察（analysis.proactive_insights_disabled=True）后触发 403 且不建任务、查询返回 disabled=True；
   - 非项目成员 404、同项目非所有者 403、预算汇总准确性与 ANALYSIS_AUTONOMOUS_TASK 白名单审计核验。
"""

from __future__ import annotations

import asyncio
import base64
import copy
import io
import json
import secrets
import ssl
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from decimal import Decimal
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import httpx2 as httpx
import polars as pl
import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.usage import RequestUsage
from sqlalchemy import create_engine, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.pool import NullPool

from app.ai.gateway import InnerModelBuilder
from app.ai.providers import build_provider_key_aad
from app.auth import TenantContext
from app.auth.guard import build_cli_tenant_context, utc_now
from app.auth.permissions import (
    AI_ASSISTANT_USE,
    ANALYSIS_CANVAS_EXECUTE,
    ANALYSIS_CANVAS_MANAGE,
    ANALYSIS_CANVAS_READ,
    ANALYSIS_DATASET_MANAGE,
    ANALYSIS_DATASET_READ,
    ANALYSIS_PYTHON_AUTHOR,
    ORG_DEPARTMENT_READ,
    USER_EMPLOYEE_READ,
)
from app.auth.tenant_audit import TENANT_AUDIT_DETAIL_WHITELIST, TenantAuditAction
from app.core.config_registry import (
    ANALYSIS_AUTONOMOUS_MAX_STEPS_KEY,
    ANALYSIS_AUTONOMOUS_TOKEN_BUDGET_KEY,
    ANALYSIS_MODEL_TIER_GRANTS_KEY,
    ANALYSIS_PROACTIVE_INSIGHTS_DISABLED_KEY,
)
from app.core.config_store import (
    ConfigChangeAction,
    ConfigChangeInput,
    ConfigStore,
    bind_config_store,
    read_tenant_config_version,
)
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import SecretBox, generate_encryption_key
from app.db.ai_enums import AiProviderCode, AiScene
from app.db.platform.ai import AiModel, AiPlatformSceneRoute, AiProvider
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.tenant.analysis import (
    AnalysisAutonomousStatus,
    AnalysisAutonomousStepStatus,
    AnalysisAutonomousTask,
    AnalysisCanvas,
    AnalysisDraft,
    DatasetModelAccessLevel,
)
from app.db.tenant.audit import TenantAuditEvent
from app.db.tenant.data_sources import DataSourceDbKind
from app.main import create_app
from app.modules.analysis import autonomous_service
from app.modules.analysis import phase3_autonomous_schemas as p3
from app.modules.data_sources.extended_connectors import (
    _UNIFORM_UNREACHABLE_MESSAGE,
    ClickHouseHttpConnectorConfig,
    ExtendedConnectorTarget,
    HttpJsonConnectorConfig,
    RemoteFileHttpsConnectorConfig,
    _PinnedPublicIpBackend,
    assert_clickhouse_readonly_select,
    extract_extended_table_sync,
    inspect_extended_tables_sync,
    probe_extended_connection_sync,
    validate_and_resolve_external_url,
    validate_connector_config,
)
from app.tenancy import TenantEnginePool, open_tenant_session
from tests.api.test_analysis_chat import ANALYSIS
from tests.api.test_analysis_projects_and_policies_api import _grant_tenant_role
from tests.api.test_data_sources import _auth, _login_tenant, _make_settings
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import build_golden_sample, cleanup_golden_sample

_VALID_FINDING_CATEGORIES = frozenset({"fact", "statistical_finding", "hypothesis", "recommendation", "limitation"})


def _public_dns(_host: str, _port: int) -> list[str]:
    return ["93.184.216.34"]


# ===========================================================================
# 1. 扩展只读连接器：SSRF 防护、connector_config 白名单、ClickHouse 只读 SQL 与三类连接器离线测试
# ===========================================================================


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://api.example.com/v1/sales",
        "file:///etc/passwd",
        "ftp://files.example.com/data.csv",
        "gopher://api.example.com:70/1",
        "https://user:secret@api.example.com/v1/sales",
        "https:///only-path",
        "https://localhost/v1/sales",
        "https://api.localhost/v1/sales",
        "https://metadata.google.internal/computeMetadata/v1/",
        "https://127.0.0.1/v1/sales",
        "https://10.0.0.1/v1/sales",
        "https://172.16.0.1/v1/sales",
        "https://192.168.1.1/v1/sales",
        "https://169.254.169.254/latest/meta-data/",
        "https://100.64.0.1/v1/sales",
        "https://[::1]/v1/sales",
        "https://[::ffff:127.0.0.1]/v1/sales",
        "https://[::ffff:10.0.0.1]/v1/sales",
        "https://[::ffff:169.254.169.254]/latest/meta-data/",
        "https://2130706433/v1/sales",
        "https://0x7f000001/v1/sales",
    ],
)
def test_ssrf_url_blocking_matrix(bad_url: str) -> None:
    """SSRF 拦截矩阵：禁止非 HTTPS、内嵌凭据、本地主机、私网、CGNAT、云元数据与 IPv4-mapped 私有地址。"""
    with pytest.raises(AppError) as exc_info:
        validate_and_resolve_external_url(bad_url, dns_resolver=_public_dns)
    assert exc_info.value.code is ErrorCode.PERMISSION_DENIED


def test_ssrf_dns_private_resolution_redirect_max_bytes_and_secret_redaction() -> None:
    """验证 DNS 解析到内网 IP（且不回显内网 IP）、302 重定向阻断、字节硬上限与错误脱敏。"""
    # 1. DNS 返回单个私有 IP、getaddrinfo 五元组或混合（公网 + 元数据 IP）均必须拦截，且绝不回显内网 IP。
    for resolved_list, leaked_ip in (
        (["10.20.30.40"], "10.20.30.40"),
        ([(2, 1, 6, "", ("172.16.8.9", 443))], "172.16.8.9"),
        (["93.184.216.34", "169.254.169.254"], "169.254.169.254"),
        (["::ffff:192.168.1.5"], "192.168.1.5"),
    ):
        with pytest.raises(AppError) as exc_info:
            validate_and_resolve_external_url(
                "https://rebind.example.com/sales",
                dns_resolver=lambda _h, _p, ips=resolved_list: ips,
            )
        assert exc_info.value.code is ErrorCode.PERMISSION_DENIED
        assert leaked_ip not in exc_info.value.message
        assert leaked_ip not in json.dumps(exc_info.value.detail or {}, ensure_ascii=False)

    # 2. 公网全局地址解析成功。
    ok = validate_and_resolve_external_url("https://api.example.com/v1/sales", dns_resolver=_public_dns)
    assert ok.host == "api.example.com"
    assert ok.port == 443
    assert ok.resolved_ips == ("93.184.216.34",)

    # 3. 302 重定向防 SSRF 绕过：不跟随重定向，直接 403 拦截且仅发 1 次请求。
    seen_requests: list[str] = []

    def _redirect_handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(str(request.url))
        return httpx.Response(302, headers={"Location": "https://169.254.169.254/latest/meta-data/"})

    target = ExtendedConnectorTarget(
        db_kind=DataSourceDbKind.HTTP_JSON,
        host="api.example.com",
        port=443,
        database_name="market",
        schema_name="public",
        username="reader",
        password="super-secret-bearer-token-9999",
        allowed_tables=("sales",),
        connector_config={"endpoint_path": "/v1", "auth_header_mode": "bearer", "max_bytes": 2048},
    )
    with pytest.raises(AppError) as redir_exc:
        extract_extended_table_sync(
            target,
            table_name="sales",
            transport=httpx.MockTransport(_redirect_handler),
            dns_resolver=_public_dns,
        )
    assert redir_exc.value.code is ErrorCode.PERMISSION_DENIED
    assert redir_exc.value.detail is not None
    assert redir_exc.value.detail["reason"] == "ssrf_redirect_forbidden"
    assert len(seen_requests) == 1

    # 4. 响应体超过 max_bytes 硬上限直接中止。
    oversized_payload = json.dumps([{"city": "华东", "note": "x" * 200} for _ in range(30)]).encode("utf-8")
    assert len(oversized_payload) > 2048
    with pytest.raises(AppError) as size_exc:
        extract_extended_table_sync(
            target,
            table_name="sales",
            transport=httpx.MockTransport(lambda _r: httpx.Response(200, content=oversized_payload)),
            dns_resolver=_public_dns,
        )
    assert size_exc.value.code is ErrorCode.VALIDATION_FAILED
    assert size_exc.value.detail is not None
    assert size_exc.value.detail["reason"] == "response_too_large"

    # 5. 底层网络异常包含密码、Bearer Token 与内网 IP 时必须彻底脱敏。
    def _leaky_error_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(
            "failed connecting to 10.88.1.9 with Bearer super-secret-bearer-token-9999",
            request=request,
        )

    probe_res = probe_extended_connection_sync(
        target,
        transport=httpx.MockTransport(_leaky_error_handler),
        dns_resolver=_public_dns,
    )
    assert probe_res.ok is False
    assert "super-secret-bearer-token-9999" not in probe_res.message
    assert "10.88.1.9" not in probe_res.message


def test_connector_config_rejects_secrets_and_enforces_whitelist() -> None:
    """connector_config 严格拒绝敏感凭据键（含嵌套）与未知/越界参数，放行合法非密白名单。"""
    for bad_cfg in (
        {"token": "tok_live_123"},
        {"password": "plain-password"},
        {"authorization": "Bearer abc"},
        {"api_key": "k_123"},
        {"secret": "s_123"},
        {"cookie": "sid=abc"},
        {"nested": {"access_token": "abc"}},
    ):
        with pytest.raises(AppError) as exc_info:
            validate_connector_config(DataSourceDbKind.HTTP_JSON, bad_cfg)
        assert exc_info.value.code is ErrorCode.VALIDATION_FAILED
        assert exc_info.value.detail is not None
        assert exc_info.value.detail["reason"] == "connector_config_secret_forbidden"

    # extra="forbid" 拒绝未知键与非法路径/超限参数。
    for invalid_cfg in (
        {"unknown_key": "abc"},
        {"query_timeout_seconds": 0},
        {"query_timeout_seconds": 16},
        {"max_bytes": 512},
        {"max_bytes": 20_971_521},
        {"endpoint_path": "/api/../secret"},
        {"endpoint_path": "relative/path"},
    ):
        with pytest.raises(AppError) as inv_exc:
            validate_connector_config(DataSourceDbKind.HTTP_JSON, invalid_cfg)
        assert inv_exc.value.code is ErrorCode.VALIDATION_FAILED

    http_cfg = validate_connector_config(
        DataSourceDbKind.HTTP_JSON,
        {
            "endpoint_path": "/v1/exports",
            "records_path": "data.items",
            "auth_header_mode": "bearer",
            "query_timeout_seconds": 12,
            "max_bytes": 1_048_576,
        },
    )
    assert isinstance(http_cfg, HttpJsonConnectorConfig)
    assert http_cfg.records_path == "data.items"

    ch_cfg = validate_connector_config(
        DataSourceDbKind.CLICKHOUSE_HTTP,
        {"endpoint_path": "/", "auth_header_mode": "basic", "query_timeout_seconds": 8},
    )
    assert isinstance(ch_cfg, ClickHouseHttpConnectorConfig)

    file_cfg = validate_connector_config(
        DataSourceDbKind.REMOTE_FILE_HTTPS,
        {"endpoint_path": "/datasets", "file_format": "parquet", "auth_header_mode": "none"},
    )
    assert isinstance(file_cfg, RemoteFileHttpsConnectorConfig)
    assert file_cfg.file_format == "parquet"


@pytest.mark.parametrize(
    "bad_sql",
    [
        "SELECT 1; DROP TABLE sales",
        "SELECT 1; SELECT 2",
        "SELECT 1 -- hidden comment",
        "SELECT /* comment */ 1",
        "INSERT INTO sales VALUES (1)",
        "UPDATE sales SET price = 0",
        "DELETE FROM sales WHERE id = 1",
        "ALTER TABLE sales DROP COLUMN price",
        "DROP TABLE sales",
        "CREATE TABLE evil (id Int64)",
        "TRUNCATE TABLE sales",
        "SYSTEM FLUSH LOGS",
        "SELECT * FROM system.users",
        "ATTACH TABLE sales",
        "DETACH TABLE sales",
        "GRANT ALL ON *.* TO reader",
        "REVOKE SELECT ON sales FROM reader",
        "KILL QUERY WHERE query_id = '1'",
        "SET readonly = 0",
        "SELECT 1 SETTINGS readonly = 0",
        "OPTIMIZE TABLE sales FINAL",
        "SELECT * FROM url('http://127.0.0.1:8123', 'RawBLOB')",
        "SELECT * FROM `url`('http://127.0.0.1:8123', 'RawBLOB')",
        "SELECT * FROM \"remote\"('127.0.0.1', db.tbl)",
        "SELECT * FROM gcs('https://storage.googleapis.com/bucket/a.parquet')",
        "SELECT * FROM azureBlobStorage('https://acct.blob.core.windows.net/c/f.csv')",
        "SELECT * FROM file('/etc/passwd')",
    ],
)
def test_clickhouse_readonly_sql_validator_blocks_unsafe_statements(bad_sql: str) -> None:
    """ClickHouse 只读 SQL 校验器必须拦截多语句、注释、写/DDL/管理语句与外部表函数。"""
    with pytest.raises(AppError) as exc_info:
        assert_clickhouse_readonly_select(bad_sql)
    assert exc_info.value.code is ErrorCode.PERMISSION_DENIED
    assert exc_info.value.detail is not None
    assert exc_info.value.detail["reason"] == "clickhouse_readonly_violation"


def test_clickhouse_readonly_sql_validator_allows_single_select() -> None:
    sql = assert_clickhouse_readonly_select("SELECT city, sum(revenue) AS total FROM `mkt`.`sales` ORDER BY total DESC")
    assert sql.startswith("SELECT ")


def test_http_json_clickhouse_and_remote_https_files_probe_inspect_extract() -> None:
    """三类扩展只读连接器离线探活、表结构探测与纯内存 DataFrame 提取完整闭环。"""
    # --- A. HTTP JSON ---
    http_seen: list[httpx.Request] = []
    http_payload = {
        "data": {
            "items": [
                {"city": "华东", "orders": 12, "revenue": 320.5},
                {"city": "华南", "orders": 8, "revenue": 210.0},
            ]
        }
    }

    def _http_json_handler(request: httpx.Request) -> httpx.Response:
        http_seen.append(request)
        if request.url.path == "/v1/orders":
            return httpx.Response(200, json=http_payload)
        return httpx.Response(404, json={"error": "not found"})

    http_target = ExtendedConnectorTarget(
        db_kind=DataSourceDbKind.HTTP_JSON,
        host="api.example.com",
        port=443,
        database_name="market",
        schema_name="public",
        username="svc",
        password="tok_secret_value",
        allowed_tables=("orders", "missing_ep"),
        connector_config={
            "endpoint_path": "/v1",
            "records_path": "data.items",
            "auth_header_mode": "bearer",
            "query_timeout_seconds": 10,
            "max_bytes": 1_048_576,
        },
    )
    http_transport = httpx.MockTransport(_http_json_handler)
    probe_http = probe_extended_connection_sync(http_target, transport=http_transport, dns_resolver=_public_dns)
    assert probe_http.ok is True
    assert http_seen[0].method == "GET"
    assert http_seen[0].headers["Authorization"] == "Bearer tok_secret_value"

    inspected_http = inspect_extended_tables_sync(http_target, transport=http_transport, dns_resolver=_public_dns)
    assert len(inspected_http) == 2
    assert inspected_http[0].exists_in_schema is True
    assert [c.column_name for c in inspected_http[0].columns] == ["city", "orders", "revenue"]
    assert inspected_http[1].exists_in_schema is False

    df_http = extract_extended_table_sync(
        http_target,
        table_name="orders",
        columns=["city", "revenue"],
        transport=http_transport,
        dns_resolver=_public_dns,
    )
    assert df_http.columns == ["city", "revenue"]
    assert df_http.height == 2
    assert df_http["revenue"].sum() == pytest.approx(530.5)

    # 非白名单路径被 403 拒绝。
    with pytest.raises(AppError) as deny_http:
        extract_extended_table_sync(
            http_target,
            table_name="secret_admin",
            transport=http_transport,
            dns_resolver=_public_dns,
        )
    assert deny_http.value.code is ErrorCode.PERMISSION_DENIED

    # --- B. ClickHouse HTTP ---
    ch_requests: list[httpx.Request] = []

    def _clickhouse_handler(request: httpx.Request) -> httpx.Response:
        ch_requests.append(request)
        qs = parse_qs(urlsplit(str(request.url)).query)
        assert qs.get("readonly") == ["1"]
        assert qs.get("max_execution_time") == ["9"]
        assert qs.get("database") == ["analytics"]
        sql = qs["query"][0]
        if "version()" in sql:
            return httpx.Response(200, content=b'{"server_version":"24.8.1"}\n')
        if "information_schema.columns" in sql:
            lines = [
                json.dumps(
                    {
                        "table_name": "sales_daily",
                        "column_name": "region",
                        "data_type": "String",
                        "is_nullable": "NO",
                        "ordinal_position": 1,
                    }
                ),
                json.dumps(
                    {
                        "table_name": "sales_daily",
                        "column_name": "amount",
                        "data_type": "Float64",
                        "is_nullable": "NO",
                        "ordinal_position": 2,
                    }
                ),
            ]
            return httpx.Response(200, content=("\n".join(lines) + "\n").encode("utf-8"))
        rows = [
            json.dumps({"region": "华东", "amount": 150.0}),
            json.dumps({"region": "华北", "amount": 250.5}),
        ]
        return httpx.Response(200, content=("\n".join(rows) + "\n").encode("utf-8"))

    ch_target = ExtendedConnectorTarget(
        db_kind=DataSourceDbKind.CLICKHOUSE_HTTP,
        host="ch.example.com",
        port=8443,
        database_name="analytics",
        schema_name="analytics",
        username="ch_ro",
        password="ch_ro_password",
        allowed_tables=("sales_daily",),
        connector_config={"endpoint_path": "/", "auth_header_mode": "basic", "query_timeout_seconds": 9},
    )
    ch_transport = httpx.MockTransport(_clickhouse_handler)
    probe_ch = probe_extended_connection_sync(ch_target, transport=ch_transport, dns_resolver=_public_dns)
    assert probe_ch.ok is True
    assert probe_ch.server_version == "24.8.1"
    expected_basic = base64.b64encode(b"ch_ro:ch_ro_password").decode("ascii")
    assert ch_requests[0].headers["Authorization"] == f"Basic {expected_basic}"

    inspected_ch = inspect_extended_tables_sync(ch_target, transport=ch_transport, dns_resolver=_public_dns)
    assert len(inspected_ch) == 1
    assert inspected_ch[0].exists_in_schema is True
    assert [c.column_name for c in inspected_ch[0].columns] == ["region", "amount"]

    df_ch = extract_extended_table_sync(
        ch_target,
        table_name="sales_daily",
        columns=["region", "amount"],
        transport=ch_transport,
        dns_resolver=_public_dns,
    )
    assert df_ch.columns == ["region", "amount"]
    assert df_ch.height == 2
    assert df_ch["amount"].sum() == pytest.approx(400.5)

    # --- C. Remote HTTPS CSV & Parquet（纯内存零落盘） ---
    csv_bytes = "city,sku_count,gmv\n上海,10,1200.5\n北京,15,1800.0\n".encode()
    parquet_buf = io.BytesIO()
    pl.DataFrame({"city": ["深圳", "广州"], "sku_count": [20, 14], "gmv": [2100.0, 1450.5]}).write_parquet(parquet_buf)
    parquet_bytes = parquet_buf.getvalue()

    def _remote_file_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/files/market.csv":
            return httpx.Response(200, content=csv_bytes)
        if request.url.path == "/files/market.parquet":
            return httpx.Response(200, content=parquet_bytes)
        return httpx.Response(404)

    file_transport = httpx.MockTransport(_remote_file_handler)

    csv_target = ExtendedConnectorTarget(
        db_kind=DataSourceDbKind.REMOTE_FILE_HTTPS,
        host="cdn.example.com",
        port=443,
        database_name="remote_csv",
        schema_name="public",
        username="anon",
        password="unused_placeholder_password",
        allowed_tables=("market.csv",),
        connector_config={"endpoint_path": "/files", "file_format": "csv", "auth_header_mode": "none"},
    )
    assert probe_extended_connection_sync(csv_target, transport=file_transport, dns_resolver=_public_dns).ok is True
    csv_tables = inspect_extended_tables_sync(csv_target, transport=file_transport, dns_resolver=_public_dns)
    assert [c.column_name for c in csv_tables[0].columns] == ["city", "sku_count", "gmv"]
    df_csv = extract_extended_table_sync(
        csv_target, table_name="market.csv", transport=file_transport, dns_resolver=_public_dns
    )
    assert df_csv.height == 2
    assert df_csv["gmv"].sum() == pytest.approx(3000.5)

    pq_target = ExtendedConnectorTarget(
        db_kind=DataSourceDbKind.REMOTE_FILE_HTTPS,
        host="cdn.example.com",
        port=443,
        database_name="remote_pq",
        schema_name="public",
        username="anon",
        password="unused_placeholder_password",
        allowed_tables=("market.parquet",),
        connector_config={"endpoint_path": "/files", "file_format": "parquet", "auth_header_mode": "none"},
    )
    assert probe_extended_connection_sync(pq_target, transport=file_transport, dns_resolver=_public_dns).ok is True
    pq_tables = inspect_extended_tables_sync(pq_target, transport=file_transport, dns_resolver=_public_dns)
    assert [c.column_name for c in pq_tables[0].columns] == ["city", "sku_count", "gmv"]
    df_pq = extract_extended_table_sync(
        pq_target, table_name="market.parquet", transport=file_transport, dns_resolver=_public_dns
    )
    assert df_pq.height == 2
    assert df_pq["gmv"].sum() == pytest.approx(3550.5)


def test_extended_connector_blocks_dns_rebinding_pins_ip_and_hides_port_scan_oracle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """回归：阻断 DNS 重绑定 TOCTOU、固定已校验公网 IP 建连，并统一网络层错误消除内网端口盲探旁路。"""
    # 1. DNS 重绑定（首次解析返回公网 IP，请求发送前二次解析切往内网/元数据 IP）必须被拒绝。
    dns_calls = 0

    def _rebinding_dns(_host: str, _port: int) -> list[str]:
        nonlocal dns_calls
        dns_calls += 1
        if dns_calls == 1:
            return ["93.184.216.34"]
        return ["169.254.169.254"]

    target = ExtendedConnectorTarget(
        db_kind=DataSourceDbKind.HTTP_JSON,
        host="rebind.example.com",
        port=443,
        database_name="market",
        schema_name="public",
        username="svc",
        password="secret_rebind_token",
        allowed_tables=("orders",),
        connector_config={"endpoint_path": "/v1", "auth_header_mode": "bearer"},
    )
    hit_inner = False

    def _never_reached(_req: httpx.Request) -> httpx.Response:
        nonlocal hit_inner
        hit_inner = True
        return httpx.Response(200, json=[{"a": 1}])

    with pytest.raises(AppError) as rebind_exc:
        extract_extended_table_sync(
            target,
            table_name="orders",
            transport=httpx.MockTransport(_never_reached),
            dns_resolver=_rebinding_dns,
        )
    assert rebind_exc.value.code is ErrorCode.PERMISSION_DENIED
    assert rebind_exc.value.detail is not None
    assert rebind_exc.value.detail["reason"] == "ssrf_ip_forbidden"
    assert hit_inner is False

    # BL-033：合法多 IP CDN 在轮换公网全局 IP 时应放行并改绑新公网 IP，不误拒合法 CDN 域名；
    # 若轮换结果混入任一非公网地址则立即按 ssrf_ip_forbidden 拦截。
    drift_calls = 0

    def _drifting_public_dns(_host: str, _port: int) -> list[str]:
        nonlocal drift_calls
        drift_calls += 1
        return [f"93.184.216.{33 + drift_calls}"]

    cdn_hit = False

    def _cdn_ok(req: httpx.Request) -> httpx.Response:
        nonlocal cdn_hit
        cdn_hit = True
        return httpx.Response(200, json=[{"city": "上海", "revenue": 100}])

    cdn_frame = extract_extended_table_sync(
        target,
        table_name="orders",
        transport=httpx.MockTransport(_cdn_ok),
        dns_resolver=_drifting_public_dns,
    )
    assert cdn_hit is True
    assert cdn_frame.height == 1
    assert drift_calls >= 2

    # 2. _PinnedPublicIpBackend 直接向固定公网 IP 建连（绝不对主机名二次解析 DNS），并拒绝非预期域名/端口。
    connected_hosts: list[tuple[str, int]] = []

    class _FakeSock:
        def getpeername(self) -> tuple[str, int]:
            return ("93.184.216.34", 443)

    class _FakeStream:
        def get_extra_info(self, name: str) -> object:
            return _FakeSock() if name == "socket" else None

        def close(self) -> None:
            return None

    class _RecordingPinnedBackend(_PinnedPublicIpBackend):
        def _dial_pinned(self, host: str, port: int, timeout: float | None) -> _FakeStream:
            _ = timeout
            connected_hosts.append((host, port))
            return _FakeStream()

    backend = _RecordingPinnedBackend(
        expected_host="api.example.com",
        expected_port=443,
        pinned_ips=("93.184.216.34",),
    )
    import httpcore2

    def _fake_parent_connect(
        _self: object,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: object = None,
    ) -> _FakeStream:
        _ = (local_address, socket_options)
        return backend._dial_pinned(host, port, timeout)

    monkeypatch.setattr(httpcore2.SyncBackend, "connect_tcp", _fake_parent_connect)
    stream = backend.connect_tcp("api.example.com", 443, timeout=3.0)
    assert stream is not None
    assert connected_hosts == [("93.184.216.34", 443)]

    with pytest.raises(AppError) as host_exc:
        backend.connect_tcp("evil.example.com", 443, timeout=3.0)
    assert host_exc.value.code is ErrorCode.PERMISSION_DENIED
    assert host_exc.value.detail is not None
    assert host_exc.value.detail["reason"] == "ssrf_host_mismatch"

    # 3. 盲探端口旁路消除：连接拒绝、超时与证书错误对外返回完全一致的固定中文提示，不暴露端口/TLS 差异。
    class _ErrorTransport(httpx.BaseTransport):
        def __init__(self, exc: Exception) -> None:
            self._exc = exc

        def handle_request(self, request: httpx.Request) -> httpx.Response:
            _ = request
            raise self._exc

    observed_errors: list[tuple[ErrorCode, str, object]] = []
    for err in (
        httpx.ConnectError("Connection refused to 10.0.0.5:8080"),
        httpx.ConnectTimeout("timed out connecting to 10.0.0.5:8443"),
        ssl.SSLError("CERTIFICATE_VERIFY_FAILED self-signed cert"),
    ):
        with pytest.raises(AppError) as net_exc:
            extract_extended_table_sync(
                target,
                table_name="orders",
                transport=_ErrorTransport(err),
                dns_resolver=_public_dns,
            )
        observed_errors.append((net_exc.value.code, net_exc.value.message, net_exc.value.detail))

        probe_res = probe_extended_connection_sync(
            target,
            transport=_ErrorTransport(err),
            dns_resolver=_public_dns,
        )
        assert probe_res.ok is False
        assert probe_res.message == _UNIFORM_UNREACHABLE_MESSAGE
        assert "10.0.0.5" not in probe_res.message
        assert "CERTIFICATE_VERIFY_FAILED" not in probe_res.message

    assert len({(code, msg, json.dumps(det, sort_keys=True)) for code, msg, det in observed_errors}) == 1
    assert observed_errors[0] == (
        ErrorCode.VALIDATION_FAILED,
        _UNIFORM_UNREACHABLE_MESSAGE,
        {"reason": "external_connector_unreachable"},
    )


# ===========================================================================
# 2. 真实 PostgreSQL 18：有界自主探索、工作副本隔离、Undo、草稿、主动洞察开关、预算看板与审计
# ===========================================================================


async def _ensure_deepseek_provider_enabled(ps: AsyncSession, secret_box: SecretBox) -> None:
    provider = await ps.get(AiProvider, AiProviderCode.DEEPSEEK)
    cipher = secret_box.encrypt(
        "sk-test-autonomous-dummy",
        aad=build_provider_key_aad(AiProviderCode.DEEPSEEK, tenant_id=None),
    )
    if provider is None:
        ps.add(
            AiProvider(
                provider_code=AiProviderCode.DEEPSEEK,
                enabled=True,
                api_key_ciphertext=cipher,
                key_last4="ummy",
            )
        )
    else:
        provider.enabled = True
        provider.api_key_ciphertext = cipher
        provider.key_last4 = "ummy"
    await ps.flush()


def _make_test_autonomous_model_builder() -> InnerModelBuilder:
    def _respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        raw_ctx: dict[str, object] = {}
        for msg in reversed(messages):
            for part in getattr(msg, "parts", ()):
                content = getattr(part, "content", None)
                if isinstance(content, str) and content.startswith('[{"source":"autonomous_context"'):
                    fragments = json.loads(content)
                    if isinstance(fragments, list) and fragments and isinstance(fragments[0], dict):
                        raw_ctx = fragments[0]
                    break
        requested = raw_ctx.get("requested_action")
        mode = raw_ctx.get("mode")
        if mode == "proactive_insight":
            payload: dict[str, object] = {
                "action_kind": "profile_schema",
                "rationale": "核准模型完成画布主动结构巡检并提出待验证假设。",
                "proposed_findings": [
                    {
                        "category": "hypothesis",
                        "title": "各业务维度之间可能存在显著指标分化",
                        "detail": "基于当前可见结构提出假设，待运行节点核实。",
                        "confidence": "medium",
                    },
                    {
                        "category": "recommendation",
                        "title": "建议在工作副本补充汇总与异常监测",
                        "detail": "确认口径后再写入个人草稿运行。",
                        "confidence": "high",
                    },
                ],
            }
        elif isinstance(requested, str) and requested:
            payload = {
                "action_kind": requested,
                "rationale": f"核准模型确认执行「{requested}」步骤。",
                "proposed_findings": [],
            }
        else:
            payload = {
                "action_kind": "profile_schema",
                "rationale": "核准模型先盘点画布结构与可见列。",
                "proposed_findings": [],
            }
        tool_name = info.output_tools[0].name if info.output_tools else "final_result"
        return ModelResponse(
            parts=[ToolCallPart(tool_name=tool_name, args=payload)],
            usage=RequestUsage(input_tokens=560, output_tokens=240),
        )

    return lambda _target, _timeout: (FunctionModel(_respond), None)


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


@asynccontextmanager
async def _open_sessions(
    platform_url: str,
    tenant_id: UUID,
    config_store: ConfigStore,
) -> AsyncGenerator[tuple[AsyncSession, AsyncSession]]:
    engine = create_platform_engine(platform_url)
    factory = create_platform_session_factory(engine)
    pool = TenantEnginePool()
    try:
        with bind_config_store(config_store):
            async with (
                factory() as ps,
                open_tenant_session(tenant_id, platform_session=ps, engine_pool=pool) as ts,
            ):
                await ts.rollback()
                await ps.rollback()
                yield ps, ts
    finally:
        await pool.dispose_all()
        await engine.dispose()


async def _ctx_for(
    ps: AsyncSession,
    ts: AsyncSession,
    *,
    tenant_id: UUID,
    account_id: UUID,
) -> TenantContext:
    ctx = await build_cli_tenant_context(
        ps,
        ts,
        tenant_id=tenant_id,
        actor_account_id=account_id,
        clock=utc_now,
    )
    await ts.rollback()
    await ps.rollback()
    return ctx


def _create_file_dataset_http(
    client: TestClient,
    headers: dict[str, str],
    *,
    name: str,
    csv_text: str,
    project_id: str | None,
    policies: list[dict[str, object]],
) -> UUID:
    body: dict[str, object] = {
        "name": name,
        "original_filename": "market.csv",
        "batch_label": "第一批",
        "xlsx": _b64(csv_text),
        "sheet": "CSV",
        "file_format": "csv",
        "selected_columns": [
            {"index": 1, "name": "collect_id", "kind": "dimension"},
            {"index": 2, "name": "month", "kind": "dimension"},
            {"index": 3, "name": "city", "kind": "dimension"},
            {"index": 4, "name": "price", "kind": "measure"},
        ],
        "policies": policies,
    }
    if project_id is not None:
        body["project_id"] = project_id
    resp = client.post(f"{ANALYSIS}/datasets/file", headers=headers, json=body)
    assert resp.status_code == 200, resp.text
    return UUID(resp.json()["id"])


def test_autonomous_exploration_proactive_insights_budget_and_audit_on_real_pg18(
    platform_admin_url: str,
) -> None:
    """真实 PG18 全链路验证：独立工作副本、步进与预算硬阻断、暂停/恢复/停止、Undo、写个人草稿、主动洞察开关与审计。"""
    with temporary_platform_database(platform_admin_url) as (_, platform_url):
        sample = asyncio.run(build_golden_sample(platform_url))
        tenant_a = sample.tenants["A"]
        tenant_a_db_url = (
            make_url(platform_url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
        )
        enc_key = generate_encryption_key()
        secret_box = SecretBox(enc_key)
        settings = _make_settings(platform_url, secrets.token_hex(32), enc_key)

        alice = sample.accounts["赵磊"]
        alice_emp = alice.employee_ids_by_tenant["A"]
        bob = sample.accounts["李华"]
        bob_emp = bob.employee_ids_by_tenant["A"]
        outsider = sample.accounts["陈静"]
        outsider_emp = outsider.employee_ids_by_tenant["A"]

        for emp_id in (alice_emp, bob_emp, outsider_emp):
            _grant_tenant_role(
                tenant_a_db_url,
                employee_id=emp_id,
                department_id=tenant_a.departments["sales_1"],
                permission_codes=[
                    AI_ASSISTANT_USE,
                    ANALYSIS_DATASET_READ,
                    ANALYSIS_DATASET_MANAGE,
                    ANALYSIS_CANVAS_READ,
                    ANALYSIS_CANVAS_MANAGE,
                    ANALYSIS_CANVAS_EXECUTE,
                    ANALYSIS_PYTHON_AUTHOR,
                    USER_EMPLOYEE_READ,
                    ORG_DEPARTMENT_READ,
                ],
            )

        csv_text = "collect_id,month,city,price\nR1,2026-01,华东,10\nR2,2026-02,华东,20\nR3,2026-03,华南,35\n"
        app = create_app(settings=settings)
        try:
            with TestClient(app, base_url="https://testserver") as client:
                alice_headers = _auth(_login_tenant(client, username=alice.username, tenant_id=tenant_a.tenant_id))

                # 1. 在项目内创建数据集与正式画布（Alice 为 owner，Bob 为 viewer，Outsider 非成员）
                proj_resp = client.post(
                    f"{ANALYSIS}/projects",
                    headers=alice_headers,
                    json={
                        "name": "三期自主探索项目",
                        "members": [
                            {"grantee_type": "employee", "grantee_id": str(bob_emp), "role": "viewer"},
                        ],
                    },
                )
                assert proj_resp.status_code == 200, proj_resp.text
                project_id = UUID(proj_resp.json()["id"])

                ds_summary_id = _create_file_dataset_http(
                    client,
                    alice_headers,
                    name="市场监测集",
                    csv_text=csv_text,
                    project_id=str(project_id),
                    policies=[
                        {
                            "project_id": str(project_id),
                            "grantee_type": "employee",
                            "grantee_id": str(alice_emp),
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "allowed_operations": ["read", "run", "edit"],
                            "model_access_level": "summary",
                        },
                        {
                            "project_id": str(project_id),
                            "grantee_type": "employee",
                            "grantee_id": str(bob_emp),
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "allowed_operations": ["read", "run"],
                            "model_access_level": "summary",
                        },
                    ],
                )
                ds_none_id = _create_file_dataset_http(
                    client,
                    alice_headers,
                    name="禁止外发数据集",
                    csv_text=csv_text,
                    project_id=str(project_id),
                    policies=[
                        {
                            "project_id": str(project_id),
                            "grantee_type": "employee",
                            "grantee_id": str(alice_emp),
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "allowed_operations": ["read", "run", "edit"],
                            "model_access_level": "none",
                        },
                    ],
                )

                base_def = {
                    "schema_version": 2,
                    "nodes": [
                        {
                            "id": "src",
                            "type": "dataset",
                            "config_version": 1,
                            "config": {"dataset_id": str(ds_summary_id)},
                        }
                    ],
                    "edges": [],
                }
                canvas_resp = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=alice_headers,
                    json={"name": "自主探索主画布", "project_id": str(project_id), "definition": base_def},
                )
                assert canvas_resp.status_code == 200, canvas_resp.text
                canvas_id = UUID(canvas_resp.json()["id"])

                none_canvas_resp = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=alice_headers,
                    json={
                        "name": "禁外发画布",
                        "project_id": str(project_id),
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "src",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": str(ds_none_id)},
                                }
                            ],
                            "edges": [],
                        },
                    },
                )
                assert none_canvas_resp.status_code == 200, none_canvas_resp.text
                none_canvas_id = UUID(none_canvas_resp.json()["id"])

                # 涉人内置员工画布：用于验证四档上限锁定为 schema，绝不升档至 sample/detail。
                emp_ds_resp = client.post(
                    f"{ANALYSIS}/datasets",
                    headers=alice_headers,
                    json={"name": "员工视图", "definition": {"kind": "employees"}},
                )
                assert emp_ds_resp.status_code == 200, emp_ds_resp.text
                emp_ds_id = UUID(emp_ds_resp.json()["id"])
                emp_canvas_resp = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=alice_headers,
                    json={
                        "name": "涉人画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "src_emp",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": str(emp_ds_id)},
                                }
                            ],
                            "edges": [],
                        },
                    },
                )
                assert emp_canvas_resp.status_code == 200, emp_canvas_resp.text
                emp_canvas_id = UUID(emp_canvas_resp.json()["id"])

                config_store: ConfigStore = app.state.config_store
                auto_model_builder = _make_test_autonomous_model_builder()

                async def _step_auto(
                    actor_ctx: TenantContext,
                    ts_sess: AsyncSession,
                    ps_sess: AsyncSession,
                    tid: UUID,
                    req: p3.StepAutonomousTaskRequest | None = None,
                ) -> p3.AutonomousTaskItem:
                    return await autonomous_service.step_autonomous_task(
                        actor_ctx,
                        ts_sess,
                        ps_sess,
                        tid,
                        req,
                        platform_session_factory=app.state.platform_session_factory,
                        settings=settings,
                        secret_box=secret_box,
                        engine_pool=app.state.tenant_engine_pool,
                        inner_model_builder=auto_model_builder,
                    )

                async def _proactive_auto(
                    actor_ctx: TenantContext,
                    ts_sess: AsyncSession,
                    ps_sess: AsyncSession,
                    cid: UUID,
                    req: p3.GenerateProactiveInsightsRequest | None = None,
                ) -> p3.ProactiveInsightsResponse:
                    return await autonomous_service.generate_proactive_insights(
                        actor_ctx,
                        ts_sess,
                        ps_sess,
                        cid,
                        req,
                        platform_session_factory=app.state.platform_session_factory,
                        settings=settings,
                        secret_box=secret_box,
                        engine_pool=app.state.tenant_engine_pool,
                        inner_model_builder=auto_model_builder,
                    )

                async def _scenario() -> None:
                    async with _open_sessions(platform_url, tenant_a.tenant_id, config_store) as (ps, ts):
                        alice_ctx = await _ctx_for(ps, ts, tenant_id=tenant_a.tenant_id, account_id=alice.account_id)
                        bob_ctx = await _ctx_for(ps, ts, tenant_id=tenant_a.tenant_id, account_id=bob.account_id)
                        outsider_ctx = await _ctx_for(
                            ps, ts, tenant_id=tenant_a.tenant_id, account_id=outsider.account_id
                        )

                        # 读取正式画布原始定义快照，用于全程断言正式画布零变更。
                        orig_canvas = await ts.get(AnalysisCanvas, canvas_id)
                        assert orig_canvas is not None
                        original_definition = copy.deepcopy(orig_canvas.definition)
                        original_version = int(orig_canvas.version)
                        await ts.rollback()

                        # A. 配置未就绪时必须 Fail-Closed 抛出 AI_UNAVAILABLE。
                        uninit_store = ConfigStore(
                            platform_engine=None,
                            secret_box=SecretBox(generate_encryption_key()),
                        )
                        with bind_config_store(uninit_store):
                            with pytest.raises(AppError) as not_ready_exc:
                                await autonomous_service.start_autonomous_task(
                                    alice_ctx,
                                    ts,
                                    ps,
                                    p3.StartAutonomousTaskRequest(canvas_id=canvas_id, goal="检查未就绪阻断"),
                                )
                            assert not_ready_exc.value.code is ErrorCode.AI_UNAVAILABLE
                        await ts.rollback()

                        # A2. 未配置 analysis_chat 路由时（即便有随机模型 UUID 授权）也必须 Fail-Closed 503。
                        unrouted_cfg_ver = await read_tenant_config_version(ts)
                        await config_store.save_tenant_configs(
                            ps,
                            ts,
                            tenant_id=tenant_a.tenant_id,
                            actor_account_id=alice.account_id,
                            actor_employee_id=alice_emp,
                            expected_version=unrouted_cfg_ver,
                            changes=[
                                ConfigChangeInput(
                                    key=ANALYSIS_MODEL_TIER_GRANTS_KEY,
                                    action=ConfigChangeAction.SET,
                                    value=json.dumps({str(uuid4()): "detail"}),
                                )
                            ],
                        )
                        await ts.commit()
                        await ps.commit()

                        with pytest.raises(AppError) as no_route_exc:
                            await autonomous_service.start_autonomous_task(
                                alice_ctx,
                                ts,
                                ps,
                                p3.StartAutonomousTaskRequest(canvas_id=canvas_id, goal="无场景路由应 Fail-Closed"),
                            )
                        assert no_route_exc.value.code is ErrorCode.AI_UNAVAILABLE
                        assert (no_route_exc.value.detail or {}).get("reason") == "route_not_configured"
                        await ts.rollback()

                        # A3. 配置真实 analysis_chat 平台路由：主模型未获授权时 Fail-Closed 403，授权该真实模型后放行。
                        await _ensure_deepseek_provider_enabled(ps, secret_box)
                        route_model = AiModel(
                            id=uuid4(),
                            provider_code=AiProviderCode.DEEPSEEK,
                            model_name="deepseek-auto-e2e",
                            display_name="自主探索主模型",
                            input_price_per_million=Decimal("2.0"),
                            output_price_per_million=Decimal("8.0"),
                            enabled=True,
                        )
                        ps.add(route_model)
                        await ps.flush()
                        real_model_id = route_model.id
                        ps.add(
                            AiPlatformSceneRoute(
                                scene=AiScene.ANALYSIS_CHAT,
                                primary_model_id=real_model_id,
                                backup_model_id=None,
                                prompt_version="v4",
                            )
                        )
                        await ps.commit()

                        with pytest.raises(AppError) as no_grant_exc:
                            await autonomous_service.start_autonomous_task(
                                alice_ctx,
                                ts,
                                ps,
                                p3.StartAutonomousTaskRequest(canvas_id=canvas_id, goal="未授权主模型应 Fail-Closed"),
                            )
                        assert no_grant_exc.value.code is ErrorCode.PERMISSION_DENIED
                        assert (no_grant_exc.value.detail or {}).get("reason") == "model_not_authorized"
                        await ts.rollback()

                        grant_cfg_ver = await read_tenant_config_version(ts)
                        await config_store.save_tenant_configs(
                            ps,
                            ts,
                            tenant_id=tenant_a.tenant_id,
                            actor_account_id=alice.account_id,
                            actor_employee_id=alice_emp,
                            expected_version=grant_cfg_ver,
                            changes=[
                                ConfigChangeInput(
                                    key=ANALYSIS_MODEL_TIER_GRANTS_KEY,
                                    action=ConfigChangeAction.SET,
                                    value=json.dumps({str(real_model_id): "summary"}),
                                )
                            ],
                        )
                        await ts.commit()
                        await ps.commit()

                        # B. 策略为 none 的画布被 403 阻断；涉人画布上限锁定 schema。
                        with pytest.raises(AppError) as none_exc:
                            await autonomous_service.start_autonomous_task(
                                alice_ctx,
                                ts,
                                ps,
                                p3.StartAutonomousTaskRequest(canvas_id=none_canvas_id, goal="尝试绕过 none"),
                            )
                        assert none_exc.value.code is ErrorCode.PERMISSION_DENIED
                        await ts.rollback()

                        emp_task = await autonomous_service.start_autonomous_task(
                            alice_ctx,
                            ts,
                            ps,
                            p3.StartAutonomousTaskRequest(
                                canvas_id=emp_canvas_id, goal="核查涉人画布四档封顶", max_steps=2, token_budget=5000
                            ),
                        )
                        assert emp_task.model_access_level_ceiling is DatasetModelAccessLevel.SCHEMA
                        with pytest.raises(AppError) as emp_clarify_exc:
                            await _step_auto(
                                alice_ctx,
                                ts,
                                ps,
                                emp_task.id,
                                p3.StepAutonomousTaskRequest(action_kind="add_summary"),
                            )
                        assert emp_clarify_exc.value.code is ErrorCode.VALIDATION_FAILED
                        assert (emp_clarify_exc.value.detail or {}).get("reason") == (
                            "autonomous_field_clarification_required"
                        )
                        await ts.rollback()

                        emp_step = await _step_auto(
                            alice_ctx,
                            ts,
                            ps,
                            emp_task.id,
                            p3.StepAutonomousTaskRequest(
                                action_kind="add_summary",
                                instruction="按 department_name 统计人数",
                            ),
                        )
                        added_agg = [n for n in emp_step.working_plan_json["nodes"] if n["type"] == "aggregate"]
                        assert added_agg
                        assert added_agg[0]["config"]["groups"] == ["department_name"]
                        assert added_agg[0]["config"]["measures"][0]["op"] == "distinct_person"

                        # C. 非项目成员启动或读取返回 404。
                        with pytest.raises(AppError) as outsider_start_exc:
                            await autonomous_service.start_autonomous_task(
                                outsider_ctx,
                                ts,
                                ps,
                                p3.StartAutonomousTaskRequest(canvas_id=canvas_id, goal="越权探索"),
                            )
                        assert outsider_start_exc.value.code is ErrorCode.NOT_FOUND
                        await ts.rollback()

                        # D. 主自主探索全流程：启动 -> 5 种动作步进 -> 认识论分类
                        # -> 暂停/恢复 -> Undo -> 停止 -> 写入个人草稿。
                        task = await autonomous_service.start_autonomous_task(
                            alice_ctx,
                            ts,
                            ps,
                            p3.StartAutonomousTaskRequest(
                                canvas_id=canvas_id,
                                goal="分析各城市价格分布、高位异常与趋势基线",
                                max_steps=6,
                                token_budget=15000,
                            ),
                        )
                        assert task.status == AnalysisAutonomousStatus.RUNNING.value
                        assert task.model_access_level_ceiling is DatasetModelAccessLevel.SUMMARY
                        assert task.base_canvas_version == original_version
                        assert task.working_plan_json == original_definition

                        # 非项目成员查看/控制任务 -> 404；同项目非所有者 Bob -> 403。
                        with pytest.raises(AppError) as out_get_exc:
                            await autonomous_service.get_autonomous_task(outsider_ctx, ts, ps, task.id)
                        assert out_get_exc.value.code is ErrorCode.NOT_FOUND
                        await ts.rollback()

                        with pytest.raises(AppError) as bob_step_exc:
                            await _step_auto(bob_ctx, ts, ps, task.id)
                        assert bob_step_exc.value.code is ErrorCode.PERMISSION_DENIED
                        await ts.rollback()

                        # 执行全部 5 类探索动作：add_forecast 必须产出真实 ts_forecast，
                        # 未执行节点不得冒充 statistical_finding，且估算 token 与未执行状态必须显式标注。
                        for action_kind, step_inst in (
                            ("profile_schema", "盘点画布结构"),
                            ("add_summary", "按 month 和 city 求 price 总和"),
                            ("add_anomaly_check", "对 price_sum 做异常检测"),
                            ("add_forecast", "对 price_sum 按 month 和 city 预测未来 3 期"),
                            ("synthesize_findings", "综合归纳探索结论"),
                        ):
                            task = await _step_auto(
                                alice_ctx,
                                ts,
                                ps,
                                task.id,
                                p3.StepAutonomousTaskRequest(
                                    action_kind=action_kind,
                                    instruction=step_inst,
                                ),
                            )
                        assert task.used_steps == 5
                        assert len(task.steps) == 5
                        assert task.used_tokens == 4000
                        assert task.estimated_cost_micro_usd == 0
                        assert task.tokens_is_estimated is False
                        assert task.actual_cost_cny is not None
                        assert Decimal(task.actual_cost_cny) > Decimal("0")
                        assert task.nodes_executed is True
                        assert all(st.tokens_is_estimated is False for st in task.steps)
                        # profile_schema 仅结构探查保持未执行；可执行的分析节点经隔离引擎实测验证
                        assert task.steps[0].action_kind == "profile_schema"
                        assert task.steps[0].nodes_executed is False
                        assert task.steps[1].action_kind == "add_summary"
                        assert task.steps[1].nodes_executed is True
                        assert task.steps[2].action_kind == "add_anomaly_check"
                        assert task.steps[2].nodes_executed is True
                        fcst_nodes = [
                            n
                            for n in task.working_plan_json["nodes"]
                            if isinstance(n, dict) and n.get("type") == "ts_forecast"
                        ]
                        assert len(fcst_nodes) == 1
                        assert fcst_nodes[0]["config"]["time_column"] == "month"
                        assert fcst_nodes[0]["config"]["value_column"] == "price_sum"
                        assert fcst_nodes[0]["config"]["group_by"] == ["city"]
                        assert fcst_nodes[0]["config"]["horizon"] == 3

                        found_categories = {f.category for f in task.findings}
                        assert found_categories.issubset(_VALID_FINDING_CATEGORIES)
                        assert "statistical_finding" in found_categories
                        assert found_categories == {
                            "fact",
                            "statistical_finding",
                            "hypothesis",
                            "recommendation",
                            "limitation",
                        }
                        assert all(
                            f.execution_verified is True and bool(f.evidence_node_id)
                            for f in task.findings
                            if f.category == "statistical_finding"
                        )

                        # 暂停 -> 暂停中禁止步进 -> 恢复。
                        paused = await autonomous_service.pause_autonomous_task(alice_ctx, ts, ps, task.id)
                        assert paused.status == AnalysisAutonomousStatus.PAUSED.value
                        with pytest.raises(AppError) as paused_step_exc:
                            await _step_auto(alice_ctx, ts, ps, task.id)
                        assert paused_step_exc.value.code is ErrorCode.OBJECT_VERSION_CONFLICT
                        await ts.rollback()

                        resumed = await autonomous_service.resume_autonomous_task(alice_ctx, ts, ps, task.id)
                        assert resumed.status == AnalysisAutonomousStatus.RUNNING.value

                        # 确定性单步 Undo：工作副本精确回滚为第 5 步的 plan_before_json，不退还步数与 Token。
                        step5 = resumed.steps[-1]
                        assert step5.status == AnalysisAutonomousStepStatus.COMPLETED.value
                        used_steps_before_undo = resumed.used_steps
                        used_tokens_before_undo = resumed.used_tokens
                        undone = await autonomous_service.undo_last_step(alice_ctx, ts, ps, task.id)
                        assert undone.working_plan_json == step5.plan_before_json
                        assert undone.steps[-1].status == AnalysisAutonomousStepStatus.UNDONE.value
                        assert undone.used_steps == used_steps_before_undo
                        assert undone.used_tokens == used_tokens_before_undo
                        assert len(undone.findings) < len(resumed.findings)

                        # 停止任务。
                        stopped = await autonomous_service.stop_autonomous_task(alice_ctx, ts, ps, task.id)
                        assert stopped.status == AnalysisAutonomousStatus.STOPPED.value
                        assert stopped.finished_at is not None

                        # 将工作副本仅写入调用者个人草稿 AnalysisDraft，正式画布全程零变更！
                        applied = await autonomous_service.apply_task_to_draft(alice_ctx, ts, ps, task.id)
                        assert applied.applied_to_draft is True
                        assert applied.task.applied_to_draft is True
                        assert applied.working_plan_json == stopped.working_plan_json

                        draft_row = await ts.scalar(
                            select(AnalysisDraft).where(
                                AnalysisDraft.account_id == alice.account_id,
                                AnalysisDraft.employee_id == alice_emp,
                                AnalysisDraft.canvas_id == canvas_id,
                            )
                        )
                        assert draft_row is not None
                        assert draft_row.revision == applied.draft_revision
                        assert draft_row.content["definition"]["nodes"] == stopped.working_plan_json["nodes"]

                        ts.expire_all()
                        formal_canvas = await ts.get(AnalysisCanvas, canvas_id)
                        assert formal_canvas is not None
                        assert formal_canvas.definition == original_definition
                        assert int(formal_canvas.version) == original_version
                        await ts.rollback()
                        await ps.rollback()

                        # E. 步数耗尽与 Token 预算耗尽硬阻断测试。
                        step_cap_task = await autonomous_service.start_autonomous_task(
                            alice_ctx,
                            ts,
                            ps,
                            p3.StartAutonomousTaskRequest(
                                canvas_id=canvas_id, goal="盘点画布结构并验证步数上限", max_steps=1, token_budget=5000
                            ),
                        )
                        step_cap_task = await _step_auto(alice_ctx, ts, ps, step_cap_task.id)
                        assert step_cap_task.used_steps == 1
                        with pytest.raises(AppError) as step_exhaust_exc:
                            await _step_auto(alice_ctx, ts, ps, step_cap_task.id)
                        assert step_exhaust_exc.value.code is ErrorCode.ANALYSIS_LIMIT
                        ts.expire_all()
                        db_step_cap = await ts.get(AnalysisAutonomousTask, step_cap_task.id)
                        assert db_step_cap is not None
                        assert db_step_cap.status == AnalysisAutonomousStatus.BUDGET_EXHAUSTED.value
                        assert db_step_cap.used_steps == 1
                        await ts.rollback()
                        await ps.rollback()

                        token_cap_task = await autonomous_service.start_autonomous_task(
                            alice_ctx,
                            ts,
                            ps,
                            p3.StartAutonomousTaskRequest(
                                canvas_id=canvas_id, goal="验证令牌预算拦截", max_steps=4, token_budget=1000
                            ),
                        )
                        token_cap_task = await _step_auto(
                            alice_ctx,
                            ts,
                            ps,
                            token_cap_task.id,
                            p3.StepAutonomousTaskRequest(action_kind="profile_schema"),
                        )
                        assert token_cap_task.used_tokens < 1000
                        with pytest.raises(AppError) as tok_exhaust_exc:
                            await _step_auto(
                                alice_ctx,
                                ts,
                                ps,
                                token_cap_task.id,
                                p3.StepAutonomousTaskRequest(
                                    action_kind="add_summary",
                                    instruction="按 city 求 price 总和",
                                ),
                            )
                        assert tok_exhaust_exc.value.code is ErrorCode.ANALYSIS_LIMIT
                        ts.expire_all()
                        db_tok_cap = await ts.get(AnalysisAutonomousTask, token_cap_task.id)
                        assert db_tok_cap is not None
                        assert db_tok_cap.status == AnalysisAutonomousStatus.BUDGET_EXHAUSTED.value
                        assert db_tok_cap.used_steps == 1
                        await ts.rollback()
                        await ps.rollback()

                        # F. 主动洞察默认开启时可生成与查询。
                        proactive_ok = await _proactive_auto(alice_ctx, ts, ps, canvas_id)
                        assert proactive_ok.disabled is False
                        assert proactive_ok.task_id is not None
                        assert len(proactive_ok.findings) >= 2
                        assert {f.category for f in proactive_ok.findings}.issubset(_VALID_FINDING_CATEGORIES)

                        proactive_read = await autonomous_service.get_proactive_insights(alice_ctx, ts, ps, canvas_id)
                        assert proactive_read.disabled is False
                        assert proactive_read.task_id == proactive_ok.task_id
                        assert len(proactive_read.findings) == len(proactive_ok.findings)

                        # G. 租户收紧步数/预算上限并关闭主动洞察（analysis.proactive_insights_disabled=True）。
                        await ts.rollback()
                        cur_cfg_ver = await read_tenant_config_version(ts)
                        await config_store.save_tenant_configs(
                            ps,
                            ts,
                            tenant_id=tenant_a.tenant_id,
                            actor_account_id=alice.account_id,
                            actor_employee_id=alice_emp,
                            expected_version=cur_cfg_ver,
                            changes=[
                                ConfigChangeInput(
                                    key=ANALYSIS_PROACTIVE_INSIGHTS_DISABLED_KEY,
                                    action=ConfigChangeAction.SET,
                                    value=True,
                                ),
                                ConfigChangeInput(
                                    key=ANALYSIS_AUTONOMOUS_MAX_STEPS_KEY,
                                    action=ConfigChangeAction.SET,
                                    value=3,
                                ),
                                ConfigChangeInput(
                                    key=ANALYSIS_AUTONOMOUS_TOKEN_BUDGET_KEY,
                                    action=ConfigChangeAction.SET,
                                    value=6000,
                                ),
                            ],
                        )
                        await ts.commit()
                        await ps.commit()

                        # 请求超过租户上限被 422 拦截。
                        with pytest.raises(AppError) as over_steps_exc:
                            await autonomous_service.start_autonomous_task(
                                alice_ctx,
                                ts,
                                ps,
                                p3.StartAutonomousTaskRequest(canvas_id=canvas_id, goal="超租户步数上限", max_steps=4),
                            )
                        assert over_steps_exc.value.code is ErrorCode.VALIDATION_FAILED
                        await ts.rollback()

                        # 关闭主动洞察后：写触发 403 且不建新任务；只读查询返回 disabled=True, findings=[]。
                        task_count_before = int(await ts.scalar(select(sa.func.count(AnalysisAutonomousTask.id))) or 0)
                        await ts.rollback()
                        await ps.rollback()
                        with pytest.raises(AppError) as disabled_exc:
                            await _proactive_auto(alice_ctx, ts, ps, canvas_id)
                        assert disabled_exc.value.code is ErrorCode.PERMISSION_DENIED
                        assert disabled_exc.value.detail == {"reason": "proactive_insights_disabled"}
                        await ts.rollback()

                        with pytest.raises(AppError) as disabled_start_exc:
                            await autonomous_service.start_autonomous_task(
                                alice_ctx,
                                ts,
                                ps,
                                p3.StartAutonomousTaskRequest(
                                    canvas_id=canvas_id, goal="尝试启动主动模式", mode="proactive_insight"
                                ),
                            )
                        assert disabled_start_exc.value.code is ErrorCode.PERMISSION_DENIED
                        assert disabled_start_exc.value.detail == {"reason": "proactive_insights_disabled"}
                        await ts.rollback()

                        task_count_after = int(await ts.scalar(select(sa.func.count(AnalysisAutonomousTask.id))) or 0)
                        assert task_count_after == task_count_before
                        await ts.rollback()
                        await ps.rollback()

                        proactive_disabled = await autonomous_service.get_proactive_insights(
                            alice_ctx, ts, ps, canvas_id
                        )
                        assert proactive_disabled.disabled is True
                        assert proactive_disabled.findings == []
                        assert proactive_disabled.task_id is None
                        await ts.rollback()
                        await ps.rollback()

                        # H. 预算看板汇总校验 + 列表查询校验。
                        summary = await autonomous_service.get_autonomous_budget_summary(
                            alice_ctx, ts, ps, project_id=project_id, canvas_id=canvas_id
                        )
                        assert summary.max_steps_limit == 3
                        assert summary.token_budget_limit == 6000
                        assert summary.proactive_insights_disabled is True
                        assert summary.total_tasks == 4
                        assert summary.stopped_tasks == 1
                        assert summary.budget_exhausted_tasks == 2
                        assert summary.completed_tasks == 1
                        assert summary.total_used_steps == summary.personal_used_steps
                        assert summary.total_used_steps == 8  # 5 + 1 + 1 + 1（主动洞察经 1 次真实核准模型决策）
                        assert summary.total_used_tokens == 6400
                        assert summary.total_actual_tokens == 6400
                        assert summary.total_legacy_estimated_tokens == 0
                        assert summary.total_estimated_cost_micro_usd == 0
                        assert summary.tokens_is_estimated is False
                        assert Decimal(summary.total_actual_cost_cny) > Decimal("0")
                        await ts.rollback()
                        await ps.rollback()

                        listed = await autonomous_service.list_autonomous_tasks(alice_ctx, ts, ps, canvas_id=canvas_id)
                        assert listed.total == 4
                        await ts.rollback()
                        await ps.rollback()

                        # 最终复核正式画布自始至终未改动。
                        ts.expire_all()
                        final_canvas = await ts.get(AnalysisCanvas, canvas_id)
                        assert final_canvas is not None
                        assert final_canvas.definition == original_definition
                        assert int(final_canvas.version) == original_version

                asyncio.run(_scenario())

                # I. 验证 ANALYSIS_AUTONOMOUS_TASK 租户审计全链路落盘且仅含白名单摘要字段。
                t_engine = create_engine(tenant_a_db_url, poolclass=NullPool)
                try:
                    with t_engine.connect() as conn:
                        audit_rows = conn.execute(
                            select(TenantAuditEvent.detail).where(
                                TenantAuditEvent.action == TenantAuditAction.ANALYSIS_AUTONOMOUS_TASK.value
                            )
                        ).all()
                finally:
                    t_engine.dispose()

                operations = {row[0]["operation"] for row in audit_rows}
                expected_ops = {
                    "start",
                    "step",
                    "pause",
                    "resume",
                    "undo",
                    "stop",
                    "apply_to_draft",
                    "budget_exhausted",
                    "proactive_insight",
                }
                assert expected_ops.issubset(operations)
                allowed_keys = TENANT_AUDIT_DETAIL_WHITELIST[TenantAuditAction.ANALYSIS_AUTONOMOUS_TASK]
                for (detail_dict,) in audit_rows:
                    assert set(detail_dict.keys()).issubset(allowed_keys)
        finally:
            asyncio.run(cleanup_golden_sample(sample))


def test_p3_astra_r1_autonomous_model_access_field_binding_and_stale_draft_guard(
    platform_admin_url: str,
) -> None:
    """Astra R1 阻塞项 3 & 4 回归：真实主备模型四档交集、显式字段/多来源/分流端口精准绑定、
    过期画布与已有草稿防误覆写。"""
    with temporary_platform_database(platform_admin_url) as (_, platform_url):
        sample = asyncio.run(build_golden_sample(platform_url))
        tenant_a = sample.tenants["A"]
        tenant_a_db_url = (
            make_url(platform_url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
        )
        enc_key = generate_encryption_key()
        secret_box = SecretBox(enc_key)
        settings = _make_settings(platform_url, secrets.token_hex(32), enc_key)

        alice = sample.accounts["赵磊"]
        alice_emp = alice.employee_ids_by_tenant["A"]
        _grant_tenant_role(
            tenant_a_db_url,
            employee_id=alice_emp,
            department_id=tenant_a.departments["sales_1"],
            permission_codes=[
                AI_ASSISTANT_USE,
                ANALYSIS_DATASET_READ,
                ANALYSIS_DATASET_MANAGE,
                ANALYSIS_CANVAS_READ,
                ANALYSIS_CANVAS_MANAGE,
                ANALYSIS_CANVAS_EXECUTE,
                USER_EMPLOYEE_READ,
                ORG_DEPARTMENT_READ,
            ],
        )

        # 构造两组完全相反列序的非涉人市场数据与中文近义列数据集，验证字段绑定与列顺序彻底无关且绝不猜测
        csv_order_a = "month,brand,ad_spend,revenue\n2026-01,BrandA,100,300\n2026-02,BrandB,140,420\n"
        csv_order_b = "brand,month,revenue,ad_spend\nBrandA,2026-01,300,100\nBrandB,2026-02,420,140\n"
        csv_second_src = "channel,cost\n线上,80\n线下,120\n"
        csv_cn_synonym = "渠道,月度收入,累计收入\n线上,300,1200\n线下,420,1620\n"

        app = create_app(settings=settings)
        try:
            with TestClient(app, base_url="https://testserver") as client:
                alice_headers = _auth(_login_tenant(client, username=alice.username, tenant_id=tenant_a.tenant_id))

                proj_resp = client.post(
                    f"{ANALYSIS}/projects",
                    headers=alice_headers,
                    json={"name": "R1自主探索精准绑定项目"},
                )
                assert proj_resp.status_code == 200, proj_resp.text
                project_id = UUID(proj_resp.json()["id"])

                policy = [
                    {
                        "project_id": str(project_id),
                        "grantee_type": "employee",
                        "grantee_id": str(alice_emp),
                        "effect": "allow",
                        "row_scope_mode": "all_rows",
                        "allowed_operations": ["read", "run", "edit"],
                        "model_access_level": "detail",
                    }
                ]

                def _mk_ds(name: str, csv_body: str, cols: list[dict[str, object]]) -> str:
                    r = client.post(
                        f"{ANALYSIS}/datasets/file",
                        headers=alice_headers,
                        json={
                            "name": name,
                            "project_id": str(project_id),
                            "original_filename": f"{name}.csv",
                            "batch_label": "首批",
                            "xlsx": _b64(csv_body),
                            "sheet": "CSV",
                            "file_format": "csv",
                            "selected_columns": cols,
                            "policies": policy,
                        },
                    )
                    assert r.status_code == 200, r.text
                    return str(r.json()["id"])

                ds_order_a = _mk_ds(
                    "市场列序A",
                    csv_order_a,
                    [
                        {"index": 1, "name": "month", "kind": "dimension"},
                        {"index": 2, "name": "brand", "kind": "dimension"},
                        {"index": 3, "name": "ad_spend", "kind": "measure"},
                        {"index": 4, "name": "revenue", "kind": "measure"},
                    ],
                )
                ds_order_b = _mk_ds(
                    "市场列序B",
                    csv_order_b,
                    [
                        {"index": 1, "name": "brand", "kind": "dimension"},
                        {"index": 2, "name": "month", "kind": "dimension"},
                        {"index": 3, "name": "revenue", "kind": "measure"},
                        {"index": 4, "name": "ad_spend", "kind": "measure"},
                    ],
                )
                ds_second = _mk_ds(
                    "渠道成本表",
                    csv_second_src,
                    [
                        {"index": 1, "name": "channel", "kind": "dimension"},
                        {"index": 2, "name": "cost", "kind": "measure"},
                    ],
                )
                ds_cn_synonym = _mk_ds(
                    "中文近义营收表",
                    csv_cn_synonym,
                    [
                        {"index": 1, "name": "渠道", "kind": "dimension"},
                        {"index": 2, "name": "月度收入", "kind": "measure"},
                        {"index": 3, "name": "累计收入", "kind": "measure"},
                    ],
                )

                def _mk_canvas(name: str, definition: dict[str, object]) -> UUID:
                    r = client.post(
                        f"{ANALYSIS}/canvases",
                        headers=alice_headers,
                        json={"name": name, "project_id": str(project_id), "definition": definition},
                    )
                    assert r.status_code == 200, r.text
                    return UUID(r.json()["id"])

                canvas_a_id = _mk_canvas(
                    "单来源列序A画布",
                    {
                        "schema_version": 2,
                        "nodes": [
                            {"id": "src", "type": "dataset", "config_version": 1, "config": {"dataset_id": ds_order_a}}
                        ],
                        "edges": [],
                    },
                )
                canvas_b_id = _mk_canvas(
                    "单来源列序B画布",
                    {
                        "schema_version": 2,
                        "nodes": [
                            {"id": "src", "type": "dataset", "config_version": 1, "config": {"dataset_id": ds_order_b}}
                        ],
                        "edges": [],
                    },
                )
                multi_canvas_id = _mk_canvas(
                    "多来源消歧画布",
                    {
                        "schema_version": 2,
                        "nodes": [
                            {
                                "id": "src_mkt",
                                "type": "dataset",
                                "config_version": 1,
                                "config": {"dataset_id": ds_order_a},
                            },
                            {
                                "id": "src_ch",
                                "type": "dataset",
                                "config_version": 1,
                                "config": {"dataset_id": ds_second},
                            },
                        ],
                        "edges": [],
                    },
                )
                cn_synonym_canvas_id = _mk_canvas(
                    "中文近义字段消歧画布",
                    {
                        "schema_version": 2,
                        "nodes": [
                            {
                                "id": "src_cn",
                                "type": "dataset",
                                "config_version": 1,
                                "config": {"dataset_id": ds_cn_synonym},
                            }
                        ],
                        "edges": [],
                    },
                )
                split_canvas_id = _mk_canvas(
                    "分流端口消歧画布",
                    {
                        "schema_version": 2,
                        "nodes": [
                            {"id": "src", "type": "dataset", "config_version": 1, "config": {"dataset_id": ds_order_a}},
                            {
                                "id": "sp1",
                                "type": "split",
                                "config_version": 1,
                                "config": {"column": "revenue", "op": "gt", "value": 350},
                            },
                        ],
                        "edges": [
                            {
                                "id": "e1",
                                "source": "src",
                                "source_port": "output",
                                "target": "sp1",
                                "target_port": "main",
                                "ordinal": 0,
                            }
                        ],
                    },
                )

                config_store: ConfigStore = app.state.config_store
                r1_model_builder = _make_test_autonomous_model_builder()

                async def _run_r1_checks() -> None:
                    async with _open_sessions(platform_url, tenant_a.tenant_id, config_store) as (ps, ts):
                        alice_ctx = await _ctx_for(ps, ts, tenant_id=tenant_a.tenant_id, account_id=alice.account_id)

                        async def _step(
                            task_id: UUID,
                            payload: p3.StepAutonomousTaskRequest | None = None,
                        ) -> p3.AutonomousTaskItem:
                            return await autonomous_service.step_autonomous_task(
                                alice_ctx,
                                ts,
                                ps,
                                task_id,
                                payload,
                                platform_session_factory=app.state.platform_session_factory,
                                settings=settings,
                                secret_box=secret_box,
                                engine_pool=app.state.tenant_engine_pool,
                                inner_model_builder=r1_model_builder,
                            )

                        async def _set_grants(mapping: dict[UUID, str]) -> None:
                            await ts.rollback()
                            await ps.rollback()
                            ver = await read_tenant_config_version(ts)
                            await config_store.save_tenant_configs(
                                ps,
                                ts,
                                tenant_id=tenant_a.tenant_id,
                                actor_account_id=alice.account_id,
                                actor_employee_id=alice_emp,
                                expected_version=ver,
                                changes=[
                                    ConfigChangeInput(
                                        key=ANALYSIS_MODEL_TIER_GRANTS_KEY,
                                        action=ConfigChangeAction.SET,
                                        value=json.dumps({str(k): v for k, v in mapping.items()}),
                                    )
                                ],
                            )
                            await ts.commit()
                            await ps.commit()

                        # --- Blocker 3a: 真实主备模型路由四档交集验证 ---
                        # 场景 0：无 analysis_chat 主备路由时，即使租户写入任意随机模型 UUID 授权也必须 Fail-Closed 503
                        await _set_grants({uuid4(): "detail"})
                        with pytest.raises(AppError) as no_route_exc:
                            await autonomous_service.start_autonomous_task(
                                alice_ctx,
                                ts,
                                ps,
                                p3.StartAutonomousTaskRequest(canvas_id=canvas_a_id, goal="无路由阻断验证"),
                            )
                        assert no_route_exc.value.code is ErrorCode.AI_UNAVAILABLE
                        assert (no_route_exc.value.detail or {}).get("reason") == "route_not_configured"
                        await ts.rollback()
                        await _set_grants({})

                        await _ensure_deepseek_provider_enabled(ps, secret_box)
                        primary_model = AiModel(
                            id=uuid4(),
                            provider_code=AiProviderCode.DEEPSEEK,
                            model_name="deepseek-primary-r1",
                            display_name="主模型",
                            enabled=True,
                        )
                        backup_model = AiModel(
                            id=uuid4(),
                            provider_code=AiProviderCode.DEEPSEEK,
                            model_name="deepseek-backup-r1",
                            display_name="备选模型",
                            enabled=True,
                        )
                        unrelated_model = AiModel(
                            id=uuid4(),
                            provider_code=AiProviderCode.DEEPSEEK,
                            model_name="deepseek-unrelated-r1",
                            display_name="无关模型",
                            enabled=True,
                        )
                        ps.add_all([primary_model, backup_model, unrelated_model])
                        await ps.flush()
                        primary_id = primary_model.id
                        backup_id = backup_model.id
                        unrelated_id = unrelated_model.id
                        ps.add(
                            AiPlatformSceneRoute(
                                scene=AiScene.ANALYSIS_CHAT,
                                primary_model_id=primary_id,
                                backup_model_id=backup_id,
                                prompt_version="v4",
                            )
                        )
                        await ps.commit()

                        # 场景 1：空授权 -> Fail-Closed 403
                        with pytest.raises(AppError) as empty_exc:
                            await autonomous_service.start_autonomous_task(
                                alice_ctx,
                                ts,
                                ps,
                                p3.StartAutonomousTaskRequest(canvas_id=canvas_a_id, goal="空授权测试"),
                            )
                        assert empty_exc.value.code is ErrorCode.PERMISSION_DENIED
                        await ts.rollback()

                        # 场景 2：主模型 schema、无关第三模型 detail -> 上限严格锁定主模型 schema
                        # （绝不被无关模型 max 提权到 detail）
                        await _set_grants({primary_id: "schema", unrelated_id: "detail"})
                        t_schema = await autonomous_service.start_autonomous_task(
                            alice_ctx,
                            ts,
                            ps,
                            p3.StartAutonomousTaskRequest(canvas_id=canvas_a_id, goal="主模型上限锁定验证"),
                        )
                        assert t_schema.model_access_level_ceiling is DatasetModelAccessLevel.SCHEMA

                        # 场景 3：主模型 none、备选模型 summary -> 自动重验并回退到备选模型，记录 used_model_id
                        await _set_grants({primary_id: "none", backup_id: "summary"})
                        t_backup = await autonomous_service.start_autonomous_task(
                            alice_ctx,
                            ts,
                            ps,
                            p3.StartAutonomousTaskRequest(canvas_id=canvas_a_id, goal="主模型禁用切备选验证"),
                        )
                        assert t_backup.model_access_level_ceiling is DatasetModelAccessLevel.SUMMARY
                        step_bk = await _step(
                            t_backup.id,
                            p3.StepAutonomousTaskRequest(action_kind="profile_schema"),
                        )
                        assert step_bk.steps[-1].evidence_json["model_id"] == str(backup_id)
                        assert step_bk.steps[-1].evidence_json["model_name"] == "deepseek-backup-r1"
                        assert step_bk.steps[-1].model_id == backup_id
                        assert step_bk.steps[-1].model_name == "deepseek-backup-r1"

                        # 场景 3b：主模型被停用（enabled=False）、备选模型可用且获 summary 授权
                        # -> 切至备选并记录 used_model_id
                        await _set_grants({primary_id: "summary", backup_id: "summary"})
                        primary_row = await ps.get(AiModel, primary_id)
                        assert primary_row is not None
                        primary_row.enabled = False
                        await ps.commit()
                        t_disabled_primary = await autonomous_service.start_autonomous_task(
                            alice_ctx,
                            ts,
                            ps,
                            p3.StartAutonomousTaskRequest(canvas_id=canvas_a_id, goal="主模型停用切备选验证"),
                        )
                        assert t_disabled_primary.model_access_level_ceiling is DatasetModelAccessLevel.SUMMARY
                        step_dp = await _step(
                            t_disabled_primary.id,
                            p3.StepAutonomousTaskRequest(action_kind="profile_schema"),
                        )
                        assert step_dp.steps[-1].evidence_json["model_id"] == str(backup_id)
                        assert step_dp.steps[-1].model_id == backup_id
                        primary_row = await ps.get(AiModel, primary_id)
                        assert primary_row is not None
                        primary_row.enabled = True
                        await ps.commit()

                        # 场景 4：主备模型均为 none（即便无关第三模型为 detail）-> 严格 Fail-Closed 403
                        await _set_grants({primary_id: "none", backup_id: "none", unrelated_id: "detail"})
                        with pytest.raises(AppError) as both_none_exc:
                            await autonomous_service.start_autonomous_task(
                                alice_ctx,
                                ts,
                                ps,
                                p3.StartAutonomousTaskRequest(canvas_id=canvas_a_id, goal="主备均禁绝不借用无关模型"),
                            )
                        assert both_none_exc.value.code is ErrorCode.PERMISSION_DENIED
                        await ts.rollback()

                        # 恢复主模型 summary 授权用于字段绑定与草稿回归
                        await _set_grants({primary_id: "summary", backup_id: "summary"})

                        # --- Blocker 3b: 显式字段绑定与列顺序彻底无关 ---
                        for cid in (canvas_a_id, canvas_b_id):
                            tk = await autonomous_service.start_autonomous_task(
                                alice_ctx,
                                ts,
                                ps,
                                p3.StartAutonomousTaskRequest(canvas_id=cid, goal="按指令精确字段绑定", max_steps=6),
                            )
                            s1 = await _step(
                                tk.id,
                                p3.StepAutonomousTaskRequest(
                                    action_kind="add_summary",
                                    instruction="按 brand 求 revenue 总和",
                                ),
                            )
                            agg1 = s1.working_plan_json["nodes"][-1]
                            assert agg1["type"] == "aggregate"
                            assert agg1["config"]["groups"] == ["brand"]
                            assert agg1["config"]["measures"] == [
                                {"op": "sum", "column": "revenue", "alias": "revenue_sum"}
                            ]

                            s2 = await _step(
                                tk.id,
                                p3.StepAutonomousTaskRequest(
                                    action_kind="add_summary",
                                    instruction="按 month 求 ad_spend 平均",
                                ),
                            )
                            agg2 = s2.working_plan_json["nodes"][-1]
                            assert agg2["config"]["groups"] == ["month"]
                            assert agg2["config"]["measures"] == [
                                {"op": "avg", "column": "ad_spend", "alias": "ad_spend_avg"}
                            ]

                            # 显式指定未在前置汇总中的数值列做异常检测：
                            # 直连 src 并绑定 revenue，绝不静默错用 ad_spend_avg
                            s3 = await _step(
                                tk.id,
                                p3.StepAutonomousTaskRequest(
                                    action_kind="add_anomaly_check",
                                    instruction="对 revenue 做异常检测",
                                ),
                            )
                            anom_node = s3.working_plan_json["nodes"][-1]
                            assert anom_node["type"] == "window_stats"
                            assert anom_node["config"]["value_column"] == "revenue"
                            assert s3.working_plan_json["edges"][-1]["source"] == "src"

                            # 不存在字段（region / profit / 按部门统计）必须 422 autonomous_field_not_found
                            for bad_inst in ("按 region 求 profit 总和", "按部门统计"):
                                with pytest.raises(AppError) as nf_exc:
                                    await _step(
                                        tk.id,
                                        p3.StepAutonomousTaskRequest(action_kind="add_summary", instruction=bad_inst),
                                    )
                                assert nf_exc.value.code is ErrorCode.VALIDATION_FAILED
                                assert (nf_exc.value.detail or {}).get("reason") == "autonomous_field_not_found"
                                await ts.rollback()

                            # 反例 1（中文业务词，覆盖有无引导动词的全部自然中文写法）：
                            # 即使上游已存在单一汇总节点（ad_spend_avg）或局部命中了维度 month，
                            # 只要指令残余未匹配的中文业务词（如“广告花费/月份/品牌/营收/收入”），
                            # 绝不得错绑上游指标或静默退化为 count，必须 422 要求澄清。
                            for cn_action, cn_inst in (
                                ("add_summary", "按月份求广告花费平均"),
                                ("add_summary", "按 brand 求广告花费平均"),
                                ("add_summary", "按月份求 revenue 平均"),
                                ("add_summary", "按品牌求营收总和"),
                                ("add_summary", "month 维度下的广告花费"),
                                ("add_summary", "广告花费按 month 加总"),
                                ("add_summary", "按 month 看广告花费"),
                                ("add_summary", "按 month 和分类汇总 revenue"),
                                ("add_summary", "按来源统计 revenue"),
                                ("add_anomaly_check", "聚焦收入列"),
                                ("add_anomaly_check", "广告花费有没有异常"),
                                ("add_anomaly_check", "看下广告花费的离群点"),
                                ("add_anomaly_check", "数量有没有异常"),
                                ("add_anomaly_check", "人数有没有异常"),
                                ("add_forecast", "对广告花费做趋势预测"),
                                ("add_forecast", "广告花费接下来走势如何"),
                            ):
                                with pytest.raises(AppError) as clarify_exc:
                                    await _step(
                                        tk.id,
                                        p3.StepAutonomousTaskRequest(action_kind=cn_action, instruction=cn_inst),
                                    )
                                assert clarify_exc.value.code is ErrorCode.VALIDATION_FAILED
                                detail = clarify_exc.value.detail or {}
                                assert detail.get("reason") == "autonomous_field_clarification_required", (
                                    cn_inst,
                                    detail,
                                )
                                assert detail.get("available_dimensions")
                                assert detail.get("available_measures")
                                assert detail.get("unmatched_terms")
                                await ts.rollback()

                            # 反例 1b（仅传 goal 含中文业务词、instruction 为空）：绝不退化为 count 或错绑上游指标
                            goal_cn_tk = await autonomous_service.start_autonomous_task(
                                alice_ctx,
                                ts,
                                ps,
                                p3.StartAutonomousTaskRequest(
                                    canvas_id=cid,
                                    goal="按 month 汇总广告花费",
                                    max_steps=4,
                                ),
                            )
                            with pytest.raises(AppError) as goal_cn_exc:
                                await _step(
                                    goal_cn_tk.id,
                                    p3.StepAutonomousTaskRequest(action_kind="add_summary", instruction=None),
                                )
                            assert goal_cn_exc.value.code is ErrorCode.VALIDATION_FAILED
                            assert (goal_cn_exc.value.detail or {}).get("reason") == (
                                "autonomous_field_clarification_required"
                            )
                            unmatched_goal_terms = (goal_cn_exc.value.detail or {}).get("unmatched_terms")
                            assert isinstance(unmatched_goal_terms, list)
                            assert "广告花费" in unmatched_goal_terms
                            await ts.rollback()

                            # 反例 1c（步骤指令非空但仅写动作词时必须回退读取 goal，
                            # 既不丢弃 goal 精确列与聚合算子，也不放过 goal 中文业务词或缺失度量）
                            for g_text, g_action, g_inst, expect_col, expect_op in (
                                ("检测 ad_spend 异常", "add_anomaly_check", "做异常检测", "ad_spend", None),
                                ("按 month 预测 ad_spend 未来 3 期", "add_forecast", "做趋势预测", "ad_spend", None),
                                ("按 month 汇总 ad_spend", "add_summary", "做汇总", "ad_spend", "sum"),
                                ("按 month 求 ad_spend 平均", "add_summary", "做汇总", "ad_spend", "avg"),
                                ("按 month 求 ad_spend 平均", "add_summary", "求总和", "ad_spend", "sum"),
                            ):
                                g_tk = await autonomous_service.start_autonomous_task(
                                    alice_ctx,
                                    ts,
                                    ps,
                                    p3.StartAutonomousTaskRequest(canvas_id=cid, goal=g_text, max_steps=4),
                                )
                                # 先制造一个上游 avg(revenue) 汇总节点，确保不会错绑 revenue_avg
                                g_tk = await _step(
                                    g_tk.id,
                                    p3.StepAutonomousTaskRequest(
                                        action_kind="add_summary",
                                        instruction="按 month 求 revenue 平均",
                                    ),
                                )
                                g_step = await _step(
                                    g_tk.id,
                                    p3.StepAutonomousTaskRequest(action_kind=g_action, instruction=g_inst),
                                )
                                last_node = g_step.working_plan_json["nodes"][-1]
                                if g_action == "add_summary":
                                    assert last_node["config"]["groups"] == ["month"]
                                    assert last_node["config"]["measures"][0]["column"] == expect_col
                                    assert last_node["config"]["measures"][0]["op"] == expect_op
                                elif g_action == "add_forecast":
                                    assert last_node["type"] == "ts_forecast"
                                    assert last_node["config"]["time_column"] == "month"
                                    assert last_node["config"]["value_column"] == expect_col
                                    assert last_node["config"]["horizon"] == 3
                                else:
                                    assert last_node["config"]["value_column"] == expect_col

                            # goal 指定数值聚合“按 month 求平均”（缺度量）+ instruction 仅写“做汇总” -> 必须 422 澄清
                            g_miss_measure_tk = await autonomous_service.start_autonomous_task(
                                alice_ctx,
                                ts,
                                ps,
                                p3.StartAutonomousTaskRequest(canvas_id=cid, goal="按 month 求平均", max_steps=4),
                            )
                            with pytest.raises(AppError) as g_mm_exc:
                                await _step(
                                    g_miss_measure_tk.id,
                                    p3.StepAutonomousTaskRequest(action_kind="add_summary", instruction="做汇总"),
                                )
                            assert g_mm_exc.value.code is ErrorCode.VALIDATION_FAILED
                            assert (g_mm_exc.value.detail or {}).get("reason") == (
                                "autonomous_field_clarification_required"
                            )
                            await ts.rollback()

                            # goal 含中文业务词 + instruction 仅写“做异常检测” -> 即使上游有 revenue_avg 也必须 422 澄清
                            g_cn_anom_tk = await autonomous_service.start_autonomous_task(
                                alice_ctx,
                                ts,
                                ps,
                                p3.StartAutonomousTaskRequest(canvas_id=cid, goal="检测广告花费异常", max_steps=4),
                            )
                            g_cn_anom_tk = await _step(
                                g_cn_anom_tk.id,
                                p3.StepAutonomousTaskRequest(
                                    action_kind="add_summary",
                                    instruction="按 month 求 revenue 平均",
                                ),
                            )
                            with pytest.raises(AppError) as g_cn_anom_exc:
                                await _step(
                                    g_cn_anom_tk.id,
                                    p3.StepAutonomousTaskRequest(
                                        action_kind="add_anomaly_check",
                                        instruction="做异常检测",
                                    ),
                                )
                            assert g_cn_anom_exc.value.code is ErrorCode.VALIDATION_FAILED
                            assert (g_cn_anom_exc.value.detail or {}).get("reason") == (
                                "autonomous_field_clarification_required"
                            )
                            unmatched_g_anom = (g_cn_anom_exc.value.detail or {}).get("unmatched_terms")
                            assert isinstance(unmatched_g_anom, list)
                            assert "广告花费" in unmatched_g_anom
                            await ts.rollback()

                            # 对照正例：上游已有唯一汇总指标（ad_spend_avg）且含时间维度 month，
                            # 指定预测周期时产出真实 ts_forecast
                            s_chain_ok = await _step(
                                tk.id,
                                p3.StepAutonomousTaskRequest(
                                    action_kind="add_forecast",
                                    instruction="对汇总结果预测未来 3 期",
                                ),
                            )
                            fcst_chain = s_chain_ok.working_plan_json["nodes"][-1]
                            assert fcst_chain["type"] == "ts_forecast"
                            assert fcst_chain["config"]["time_column"] == "month"
                            assert fcst_chain["config"]["value_column"] == "ad_spend_avg"
                            assert fcst_chain["config"]["horizon"] == 3

                            # 反例 2（不提字段名 / 缺度量）：add_summary 缺字段、缺度量求平均，
                            # 以及原始来源（无汇总前置）直接跑异常检测/趋势预测，均必须 422 要求澄清
                            fresh_raw_tk = await autonomous_service.start_autonomous_task(
                                alice_ctx,
                                ts,
                                ps,
                                p3.StartAutonomousTaskRequest(canvas_id=cid, goal="不提字段名反例验证", max_steps=4),
                            )
                            for omit_action, omit_inst in (
                                ("add_summary", None),
                                ("add_summary", "请执行汇总"),
                                ("add_summary", "按 brand 求平均"),
                                ("add_anomaly_check", None),
                                ("add_forecast", None),
                            ):
                                with pytest.raises(AppError) as omit_exc:
                                    await _step(
                                        fresh_raw_tk.id,
                                        p3.StepAutonomousTaskRequest(action_kind=omit_action, instruction=omit_inst),
                                    )
                                assert omit_exc.value.code is ErrorCode.VALIDATION_FAILED
                                assert (omit_exc.value.detail or {}).get("reason") == (
                                    "autonomous_field_clarification_required"
                                )
                                await ts.rollback()

                            # 反例 3（单指标步骤多字段歧义）-> 422 autonomous_field_ambiguous
                            for amb_action, amb_inst in (
                                ("add_anomaly_check", "对 revenue 和 ad_spend 做异常检测"),
                                ("add_forecast", "对 revenue 和 ad_spend 做趋势预测"),
                            ):
                                with pytest.raises(AppError) as amb_col_exc:
                                    await _step(
                                        tk.id,
                                        p3.StepAutonomousTaskRequest(action_kind=amb_action, instruction=amb_inst),
                                    )
                                assert amb_col_exc.value.code is ErrorCode.VALIDATION_FAILED
                                assert (amb_col_exc.value.detail or {}).get("reason") == "autonomous_field_ambiguous"
                                await ts.rollback()

                        # 反例 4（中文多字段近义歧义）：表含「渠道、月度收入、累计收入」时，“按渠道求收入总和”
                        # 命中多个近义候选列必须 422 autonomous_field_ambiguous；精确指明“月度收入”才成功
                        tk_cn = await autonomous_service.start_autonomous_task(
                            alice_ctx,
                            ts,
                            ps,
                            p3.StartAutonomousTaskRequest(canvas_id=cn_synonym_canvas_id, goal="中文近义列测试"),
                        )
                        with pytest.raises(AppError) as cn_amb_exc:
                            await _step(
                                tk_cn.id,
                                p3.StepAutonomousTaskRequest(action_kind="add_summary", instruction="按渠道求收入总和"),
                            )
                        assert cn_amb_exc.value.code is ErrorCode.VALIDATION_FAILED
                        assert (cn_amb_exc.value.detail or {}).get("reason") == "autonomous_field_ambiguous"
                        assert (cn_amb_exc.value.detail or {}).get("candidate_fields") == ["月度收入", "累计收入"]
                        await ts.rollback()

                        s_cn_exact = await _step(
                            tk_cn.id,
                            p3.StepAutonomousTaskRequest(
                                action_kind="add_summary",
                                instruction="按渠道求月度收入总和",
                            ),
                        )
                        cn_agg = s_cn_exact.working_plan_json["nodes"][-1]
                        assert cn_agg["config"]["groups"] == ["渠道"]
                        assert cn_agg["config"]["measures"] == [
                            {"op": "sum", "column": "月度收入", "alias": "月度收入_sum"}
                        ]

                        # 多来源画布消歧：未指定来源且无唯一列 -> 422 autonomous_source_ambiguous；
                        # 显式指定来源/唯一列成功
                        tk_multi = await autonomous_service.start_autonomous_task(
                            alice_ctx,
                            ts,
                            ps,
                            p3.StartAutonomousTaskRequest(canvas_id=multi_canvas_id, goal="多来源分析"),
                        )
                        with pytest.raises(AppError) as amb_src_exc:
                            await _step(
                                tk_multi.id,
                                p3.StepAutonomousTaskRequest(action_kind="add_summary"),
                            )
                        assert amb_src_exc.value.code is ErrorCode.VALIDATION_FAILED
                        assert (amb_src_exc.value.detail or {}).get("reason") == "autonomous_source_ambiguous"
                        await ts.rollback()

                        s_multi_ok = await _step(
                            tk_multi.id,
                            p3.StepAutonomousTaskRequest(
                                action_kind="add_summary",
                                source_node_id="src_ch",
                                instruction="按 channel 求 cost 总和",
                            ),
                        )
                        assert s_multi_ok.working_plan_json["edges"][-1]["source"] == "src_ch"
                        assert s_multi_ok.working_plan_json["nodes"][-1]["config"]["groups"] == ["channel"]

                        # 分流节点端口消歧：src -> sp1 未指定端口 -> 422 autonomous_port_ambiguous；
                        # 显式指定 unmatched 成功
                        tk_split = await autonomous_service.start_autonomous_task(
                            alice_ctx,
                            ts,
                            ps,
                            p3.StartAutonomousTaskRequest(canvas_id=split_canvas_id, goal="分流分支分析"),
                        )
                        with pytest.raises(AppError) as amb_port_exc:
                            await _step(
                                tk_split.id,
                                p3.StepAutonomousTaskRequest(
                                    action_kind="add_summary",
                                    instruction="按 brand 求 revenue 总和",
                                ),
                            )
                        assert amb_port_exc.value.code is ErrorCode.VALIDATION_FAILED
                        assert (amb_port_exc.value.detail or {}).get("reason") == "autonomous_port_ambiguous"
                        await ts.rollback()

                        s_split_ok = await _step(
                            tk_split.id,
                            p3.StepAutonomousTaskRequest(
                                action_kind="add_summary",
                                source_node_id="sp1",
                                source_port="unmatched",
                                instruction="按 brand 求 revenue 总和",
                            ),
                        )
                        assert s_split_ok.working_plan_json["edges"][-1]["source"] == "sp1"
                        assert s_split_ok.working_plan_json["edges"][-1]["source_port"] == "unmatched"

                        # --- Blocker 4: 过期画布版本与已有个人草稿防静默覆写门禁 ---
                        stale_task = await autonomous_service.start_autonomous_task(
                            alice_ctx,
                            ts,
                            ps,
                            p3.StartAutonomousTaskRequest(canvas_id=canvas_a_id, goal="基于 v1 的探索任务"),
                        )
                        stale_task = await _step(
                            stale_task.id,
                            p3.StepAutonomousTaskRequest(
                                action_kind="add_summary", instruction="按 brand 求 revenue 总和"
                            ),
                        )
                        assert stale_task.base_canvas_version == 1

                        # 先为 Alice 写入一条已有个人草稿，再将正式画布从 v1 升级到 v2
                        seeded_rev = uuid4()
                        seeded_draft_content = {
                            "canvas_id": str(canvas_a_id),
                            "version": 2,
                            "project_id": str(project_id),
                            "dataset_versions": {},
                            "definition": {"schema_version": 2, "nodes": [], "edges": []},
                            "parameters": [],
                        }
                        ts.add(
                            AnalysisDraft(
                                revision=seeded_rev,
                                account_id=alice.account_id,
                                employee_id=alice_emp,
                                canvas_id=canvas_a_id,
                                content=seeded_draft_content,
                            )
                        )
                        live_c = await ts.get(AnalysisCanvas, canvas_a_id)
                        assert live_c is not None
                        live_c.version = 2
                        await ts.commit()

                        # 1) 过期任务（base_canvas_version=1 != live=2）调用 apply_task_to_draft
                        # -> 409 autonomous_canvas_version_stale，原草稿零改动
                        with pytest.raises(AppError) as stale_exc:
                            await autonomous_service.apply_task_to_draft(alice_ctx, ts, ps, stale_task.id)
                        assert stale_exc.value.code is ErrorCode.OBJECT_VERSION_CONFLICT
                        assert (stale_exc.value.detail or {}).get("reason") == "autonomous_canvas_version_stale"
                        await ts.rollback()

                        untouched_draft = await ts.scalar(
                            select(AnalysisDraft).where(
                                AnalysisDraft.account_id == alice.account_id,
                                AnalysisDraft.employee_id == alice_emp,
                                AnalysisDraft.canvas_id == canvas_a_id,
                            )
                        )
                        assert untouched_draft is not None
                        assert untouched_draft.revision == seeded_rev
                        await ts.rollback()

                        # 2) 基于最新 v2 发起新任务：未携带 expected_draft_revision 时
                        # -> 409 existing_draft_confirmation_required，原草稿零改动
                        fresh_task = await autonomous_service.start_autonomous_task(
                            alice_ctx,
                            ts,
                            ps,
                            p3.StartAutonomousTaskRequest(canvas_id=canvas_a_id, goal="基于 v2 的最新探索"),
                        )
                        fresh_task = await _step(
                            fresh_task.id,
                            p3.StepAutonomousTaskRequest(
                                action_kind="add_summary", instruction="按 month 求 ad_spend 总和"
                            ),
                        )
                        with pytest.raises(AppError) as confirm_exc:
                            await autonomous_service.apply_task_to_draft(alice_ctx, ts, ps, fresh_task.id)
                        assert confirm_exc.value.code is ErrorCode.OBJECT_VERSION_CONFLICT
                        assert (confirm_exc.value.detail or {}).get("reason") == "existing_draft_confirmation_required"
                        assert (confirm_exc.value.detail or {}).get("current_draft_revision") == str(seeded_rev)
                        await ts.rollback()

                        # 3) 传入过期 expected_draft_revision -> 409 draft_revision_conflict，原草稿零改动
                        with pytest.raises(AppError) as bad_rev_exc:
                            await autonomous_service.apply_task_to_draft(
                                alice_ctx,
                                ts,
                                ps,
                                fresh_task.id,
                                payload=p3.ApplyAutonomousDraftRequest(
                                    expected_canvas_version=2,
                                    expected_draft_revision=uuid4(),
                                ),
                            )
                        assert bad_rev_exc.value.code is ErrorCode.OBJECT_VERSION_CONFLICT
                        assert (bad_rev_exc.value.detail or {}).get("reason") == "draft_revision_conflict"
                        await ts.rollback()

                        # 4) 传入精确匹配的 expected_draft_revision -> 200 成功覆写个人草稿，正式画布仍保持 v2 不变
                        applied_ok = await autonomous_service.apply_task_to_draft(
                            alice_ctx,
                            ts,
                            ps,
                            fresh_task.id,
                            payload=p3.ApplyAutonomousDraftRequest(
                                expected_canvas_version=2,
                                expected_draft_revision=seeded_rev,
                            ),
                        )
                        assert applied_ok.applied_to_draft is True
                        assert applied_ok.draft_revision != seeded_rev
                        updated_draft = await ts.scalar(
                            select(AnalysisDraft).where(
                                AnalysisDraft.account_id == alice.account_id,
                                AnalysisDraft.employee_id == alice_emp,
                                AnalysisDraft.canvas_id == canvas_a_id,
                            )
                        )
                        assert updated_draft is not None
                        assert updated_draft.revision == applied_ok.draft_revision
                        assert updated_draft.content["definition"]["nodes"][-1]["config"]["groups"] == ["month"]

                asyncio.run(_run_r1_checks())
        finally:
            asyncio.run(cleanup_golden_sample(sample))


def test_autonomous_forecast_uses_real_ts_forecast_and_truthful_unexecuted_estimated_labels() -> None:
    """验证 add_forecast 使用真实 ts_forecast，且估算 token 与未执行节点绝不冒充统计发现。"""
    from types import SimpleNamespace
    from typing import cast

    from pydantic import ValidationError

    from app.engine.analytics.plan import Plan

    # 1. 契约红线：未执行验证的发现项绝不允许归类为 statistical_finding
    with pytest.raises(ValidationError):
        p3.AutonomousFindingItem(
            category="statistical_finding",
            title="未执行伪统计发现",
            detail="尚未运行计算",
            evidence_node_id="auto_fcst_1",
            confidence="medium",
            execution_verified=False,
        )

    # 2. _apply_exploration_step 直接验证 add_forecast 与认识论/未执行标注
    src_city_only = autonomous_service._AutonomousSourceSpec(
        node_id="src_city",
        port="output",
        source_name="城市销售表",
        dimensions=("city",),
        measures=("price",),
        person_related=False,
    )
    city_plan = {
        "schema_version": 2,
        "nodes": [
            {"id": "src_city", "type": "dataset", "config_version": 1, "config": {"dataset_id": str(uuid4())}},
            {
                "id": "agg_city",
                "type": "aggregate",
                "config_version": 1,
                "config": {
                    "groups": ["city"],
                    "measures": [{"op": "sum", "column": "price", "alias": "price_sum"}],
                },
            },
        ],
        "edges": [
            {
                "id": "e1",
                "source": "src_city",
                "source_port": "output",
                "target": "agg_city",
                "target_port": "main",
                "ordinal": 0,
            }
        ],
    }
    ctx_city = autonomous_service._AutonomousCanvasContext(
        canvas=cast(AnalysisCanvas, SimpleNamespace(id=uuid4(), version=1, project_id=None)),
        plan=Plan.model_validate(city_plan),
        can_edit_canvas=True,
        project_archived=False,
        source_node_id="src_city",
        source_nodes=(src_city_only,),
        source_count=1,
        dimensions=("city",),
        measures=("price",),
        person_related=False,
        model_access_level_ceiling=DatasetModelAccessLevel.SUMMARY,
        model_denied_reason=None,
        model_denied_message=None,
    )

    # 无时间列（仅有 city）-> 禁止用 window_stats moving_avg 冒充预测，必须 422 澄清
    with pytest.raises(AppError) as no_time_exc:
        autonomous_service._apply_exploration_step(
            working_plan=city_plan,
            action_kind="add_forecast",
            step_no=2,
            goal="预测 price_sum 未来 3 期",
            instruction="对 price_sum 预测未来 3 期",
            canvas_ctx=ctx_city,
            effective_ceiling=DatasetModelAccessLevel.SUMMARY,
        )
    assert no_time_exc.value.code is ErrorCode.VALIDATION_FAILED
    assert (no_time_exc.value.detail or {}).get("reason") == "autonomous_field_clarification_required"

    # 有时间列 month 但缺少预测周期/期数 -> 必须 422 澄清
    src_ts = autonomous_service._AutonomousSourceSpec(
        node_id="src_ts",
        port="output",
        source_name="月度销售表",
        dimensions=("month", "city"),
        measures=("revenue",),
        person_related=False,
    )
    ts_plan = {
        "schema_version": 2,
        "nodes": [{"id": "src_ts", "type": "dataset", "config_version": 1, "config": {"dataset_id": str(uuid4())}}],
        "edges": [],
    }
    ctx_ts = autonomous_service._AutonomousCanvasContext(
        canvas=cast(AnalysisCanvas, SimpleNamespace(id=uuid4(), version=1, project_id=None)),
        plan=Plan.model_validate(ts_plan),
        can_edit_canvas=True,
        project_archived=False,
        source_node_id="src_ts",
        source_nodes=(src_ts,),
        source_count=1,
        dimensions=("month", "city"),
        measures=("revenue",),
        person_related=False,
        model_access_level_ceiling=DatasetModelAccessLevel.SUMMARY,
        model_denied_reason=None,
        model_denied_message=None,
    )
    with pytest.raises(AppError) as no_horizon_exc:
        autonomous_service._apply_exploration_step(
            working_plan=ts_plan,
            action_kind="add_forecast",
            step_no=1,
            goal="按 month 预测 revenue 趋势",
            instruction="按 month 预测 revenue",
            canvas_ctx=ctx_ts,
            effective_ceiling=DatasetModelAccessLevel.SUMMARY,
        )
    assert no_horizon_exc.value.code is ErrorCode.VALIDATION_FAILED
    assert (no_horizon_exc.value.detail or {}).get("reason") == "autonomous_field_clarification_required"

    # 明确时间列 month + 指标 revenue + 分组 city + 周期 未来 4 期 -> 产出真实 ts_forecast
    # 且未执行节点不冒充 statistical_finding
    plan_after, summary, findings, evidence = autonomous_service._apply_exploration_step(
        working_plan=ts_plan,
        action_kind="add_forecast",
        step_no=1,
        goal="按 month 和 city 预测 revenue 未来 4 期",
        instruction="按 month 和 city 预测 revenue 未来 4 期",
        canvas_ctx=ctx_ts,
        effective_ceiling=DatasetModelAccessLevel.SUMMARY,
    )
    added = plan_after["nodes"][-1]
    assert added["type"] == "ts_forecast"
    assert added["config"]["time_column"] == "month"
    assert added["config"]["value_column"] == "revenue"
    assert added["config"]["group_by"] == ["city"]
    assert added["config"]["horizon"] == 4
    assert "尚未执行" in summary or "未执行" in summary
    assert all(f.category != "statistical_finding" for f in findings)
    assert all(f.execution_verified is False for f in findings)
    assert evidence["nodes_executed"] is False
    assert evidence["execution_status"] == "plan_only_unexecuted"
    assert evidence["tokens_accounting_mode"] == "actual"
