"""第五批交付单元回归测试（BL-033 / BL-042 / BL-020）。

覆盖：
1. BL-033 ClickHouse SQL 词法/语法级只读校验：
   - 允许合法反引号/双引号保留字列名（`set` / `replace` / `delete` / `into` / `format`）与 CTE / 多表 JOIN；
   - 拦截写/DDL、注释、分号多语句、嵌套子查询与逗号连接表引用位中的任意表函数调用及已知高危外部表函数；
2. BL-033 HTTPS 连接级防 DNS 重绑定与 TLS 主机名核验：
   - 使用本地内存自签 CA + 临时 TLS 服务端与真实 httpcore2/httpx 客户端，实证 `_PinnedPublicIpBackend.connect_tcp`
     与 `_VerifiedTlsPinStream.start_tls` 被真实调用、建连零系统 DNS 解析、SAN 匹配通过、SAN 不匹配失败、
     关闭证书/主机名校验被拒、CDN 公网 IP 轮换通过、混杂内网 IP / 重绑定立即阻断；
3. BL-042 隔离进程 IPC 异常与 Rust `PanicException`（`BaseException`）确定性映射为 `LimitExceeded` / `Exit.LIMIT`；
4. BL-020 `AssetCapabilities` 去别名（ADR 0012）、项目硬上限、跨项目分享与反自我提权/间接续权。
"""

from __future__ import annotations

import datetime as dt
import http.server
import io
import ipaddress
import os
import socket
import ssl
import sys
import tempfile
import threading
from pathlib import Path
from uuid import uuid4

import httpx2 as httpx
import polars as pl
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from app.auth.analysis_shares import (
    DENIED_ASSET_CAPABILITIES,
    AssetCapabilities,
    AssetShareSpec,
    SubjectMemberships,
    merge_capabilities,
    validate_reshare_mutation,
)
from app.core.errors import AppError, ErrorCode
from app.db.tenant.analysis import AnalysisAssetShare, AnalysisShareAssetType, AnalysisShareGranteeType
from app.engine.analytics import worker as analytics_worker
from app.engine.analytics.isolation import Exit, LimitExceeded, Pipe
from app.modules.data_sources import extended_connectors as ec

# ---------------------------------------------------------------------------
# 一、BL-033：ClickHouse 词法/语法级只读校验
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "sql",
    [
        (
            "SELECT `set`, `replace`, `delete`, `into`, `format` "
            "FROM `analytics`.`orders` WHERE status = 'delete into outfile'"
        ),
        'SELECT "set", "format", "system" FROM "analytics"."events" LIMIT 100',
        "SELECT id, amount FROM analytics.orders JOIN analytics.dim_store ON orders.store_id = dim_store.id",
        (
            "WITH recent AS (SELECT id, `set` AS grp FROM analytics.orders WHERE amount > 0) "
            "SELECT r.grp, d.name FROM recent r LEFT JOIN analytics.dim d ON r.id = d.id"
        ),
        "SELECT a.id, b.val FROM analytics.t1 a, analytics.t2 b WHERE a.id = b.id",
        "SELECT * FROM (SELECT id, `replace` FROM analytics.orders) sub LIMIT 10;",
    ],
)
def test_bl033_clickhouse_lexer_allows_valid_readonly_queries(sql: str) -> None:
    cleaned = ec.assert_clickhouse_readonly_select(sql)
    assert cleaned
    assert not cleaned.endswith(";")


@pytest.mark.parametrize(
    "sql",
    [
        # 写操作 / DDL / 管理 / 外写 / 多语句 / 注释
        "INSERT INTO analytics.orders VALUES (1)",
        "DROP TABLE analytics.orders",
        "ALTER TABLE analytics.orders DELETE WHERE id = 1",
        "SYSTEM RELOAD DICTIONARY d",
        "SELECT * FROM analytics.orders INTO OUTFILE '/tmp/x'",
        "SELECT * FROM analytics.orders FORMAT JSONEachRow",
        "SELECT 1; SELECT 2",
        "SELECT 1 -- comment",
        "SELECT /* block */ 1",
        "SELECT 1 #! shebang",
        # 已知高危外部表函数（未引号、反引号、双引号、带库前缀）
        "SELECT * FROM url('https://169.254.169.254/latest', 'RawBLOB')",
        "SELECT * FROM `url`('https://169.254.169.254/latest', 'RawBLOB')",
        "SELECT * FROM \"s3\"('https://bucket/key')",
        "SELECT * FROM default.remote('127.0.0.1:9000', 'system', 'tables')",
        # 未知自定义表函数出现在 FROM / JOIN / 逗号连接 / CTE / 嵌套子查询中
        "SELECT * FROM custom_ext_func('arg')",
        "SELECT * FROM analytics.custom_ext_func('arg')",
        "SELECT * FROM analytics.orders JOIN custom_join_fn('arg') ON 1=1",
        "SELECT * FROM analytics.orders, custom_comma_fn('arg')",
        "SELECT * FROM analytics.orders, analytics.dim, evil_third_table('http://127.0.0.1')",
        "WITH cte AS (SELECT * FROM custom_cte_fn('x')) SELECT * FROM cte",
        "SELECT * FROM (SELECT * FROM analytics.t1, nested_table_fn('x')) sub",
        "SELECT * FROM (SELECT * FROM analytics.t1 LEFT JOIN `nested_fn`('x') ON 1=1) sub",
        # 括号不配平 / 未闭合字面量
        "SELECT (1 + 2 FROM analytics.orders",
        "SELECT 'unterminated FROM analytics.orders",
        "SELECT `unterminated FROM analytics.orders",
    ],
)
def test_bl033_clickhouse_lexer_blocks_dangerous_and_nested_table_functions(sql: str) -> None:
    with pytest.raises(AppError) as exc_info:
        ec.assert_clickhouse_readonly_select(sql)
    assert exc_info.value.code is ErrorCode.PERMISSION_DENIED
    assert (exc_info.value.detail or {}).get("reason") == "clickhouse_readonly_violation"


# ---------------------------------------------------------------------------
# 二、BL-033：真实本地 TLS 服务端 + httpcore2 绑定后端连接级实测
# ---------------------------------------------------------------------------


def _generate_ephemeral_ca_and_leaf(tmp_dir: Path, *, san_dns: str) -> tuple[Path, Path, Path]:
    """在临时目录生成仅用于本机单元测试的 CA 证书与指定 SAN 域名的服务端证书。"""
    now = dt.datetime.now(dt.UTC)

    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Batch5 Test Root CA")])
    ca_ski = x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key())
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_subject)
        .issuer_name(ca_subject)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(hours=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(ca_ski, critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(ca_ski), critical=False)
        .sign(ca_key, hashes.SHA256())
    )

    leaf_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    leaf_subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, san_dns)])
    leaf_cert = (
        x509.CertificateBuilder()
        .subject_name(leaf_subject)
        .issuer_name(ca_subject)
        .public_key(leaf_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(hours=1))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=True,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(leaf_key.public_key()), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(ca_ski), critical=False)
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(san_dns)]), critical=False)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .sign(ca_key, hashes.SHA256())
    )

    ca_path = tmp_dir / f"ca-{san_dns}.pem"
    cert_path = tmp_dir / f"cert-{san_dns}.pem"
    key_path = tmp_dir / f"key-{san_dns}.pem"
    ca_path.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
    cert_path.write_bytes(leaf_cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        leaf_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    return ca_path, cert_path, key_path


class _QuietJsonHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        payload = b'[{"id": 1, "ok": true}]'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: object) -> None:
        return


def _start_local_tls_server(cert_path: Path, key_path: Path) -> tuple[http.server.HTTPServer, int, threading.Thread]:
    server = http.server.HTTPServer(("127.0.0.1", 0), _QuietJsonHandler)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, port, thread


def test_bl033_is_public_global_ip_strictly_rejects_private_loopback_and_metadata() -> None:
    """无 monkeypatch 下验证全局公网地址白名单本身阻断所有回环、私网、云元数据与 IPv4 映射地址。"""
    for bad in ("127.0.0.1", "10.0.0.1", "172.16.0.1", "192.168.1.1", "169.254.169.254", "::1", "::ffff:127.0.0.1"):
        assert ec._is_public_global_ip(ipaddress.ip_address(bad)) is False
    assert ec._is_public_global_ip(ipaddress.ip_address("93.184.216.34")) is True

    # 混杂公网 + 私网 DNS 解析必须立即拦截
    with pytest.raises(AppError) as mixed_exc:
        ec.validate_and_resolve_external_url(
            "https://mixed.example.test/api",
            dns_resolver=lambda _h, _p: ["93.184.216.34", "127.0.0.1"],
        )
    assert mixed_exc.value.code is ErrorCode.PERMISSION_DENIED
    assert (mixed_exc.value.detail or {}).get("reason") == "ssrf_ip_forbidden"


def test_bl033_httpcore2_pinned_backend_real_tls_verify_sni_zero_os_dns_and_cdn_rotation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """连接级实测：真实本地 TLS 服务端 + httpcore2 绑定后端验证零系统 DNS、TLS 主机名校验与 CDN 轮换。"""
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        ca_good, cert_good, key_good = _generate_ephemeral_ca_and_leaf(tmp_dir, san_dns="cdn.example.test")
        ca_bad, cert_bad, key_bad = _generate_ephemeral_ca_and_leaf(tmp_dir, san_dns="wrong.example.test")

        srv_good, port_good, th_good = _start_local_tls_server(cert_good, key_good)
        srv_bad, port_bad, th_bad = _start_local_tls_server(cert_bad, key_bad)

        try:
            # 仅为本机 TLS 模拟服务端放行 127.0.0.1（保留其余私网如 10.0.0.1 仍被拒）
            orig_public = ec._is_public_global_ip
            monkeypatch.setattr(
                ec,
                "_is_public_global_ip",
                lambda addr: True if str(addr) == "127.0.0.1" else orig_public(addr),
            )

            # 1. 强制关闭证书/主机名校验的 SSLContext 必须立即被 _ReadonlyHttpsGuardTransport 拒绝
            insecure_ctx = ssl.create_default_context(cafile=str(ca_good))
            insecure_ctx.check_hostname = False
            with pytest.raises(AppError) as tls_req_exc:
                ec._ReadonlyHttpsGuardTransport(
                    expected_host="cdn.example.test",
                    expected_port=port_good,
                    pinned_ips=("127.0.0.1",),
                    ssl_context=insecure_ctx,
                )
            assert tls_req_exc.value.code is ErrorCode.PERMISSION_DENIED
            assert (tls_req_exc.value.detail or {}).get("reason") == "tls_verification_required"

            # 2. 真实 TLS 握手 + httpcore2 调用 _PinnedPublicIpBackend.connect_tcp 与 _VerifiedTlsPinStream.start_tls
            #    且系统 socket.getaddrinfo 在整个建连过程中零调用（彻底消除二次 DNS 解析与重绑定）
            client_ssl_good = ssl.create_default_context(cafile=str(ca_good))
            client_ssl_good.minimum_version = ssl.TLSVersion.TLSv1_2
            client_ssl_good.verify_mode = ssl.CERT_REQUIRED
            client_ssl_good.check_hostname = True

            dns_calls = {"n": 0}

            def _rotating_cdn_dns(_host: str, _port: int) -> list[str]:
                dns_calls["n"] += 1
                # 首轮模拟初始节点 93.184.216.34，次轮轮换为本地模拟公网节点 127.0.0.1
                return ["93.184.216.34"] if dns_calls["n"] == 1 else ["127.0.0.1"]

            connect_calls: list[tuple[str, int, tuple[str, ...]]] = []
            tls_sni_calls: list[str | None] = []
            orig_connect_tcp = ec._PinnedPublicIpBackend.connect_tcp
            orig_start_tls = ec._VerifiedTlsPinStream.start_tls

            def _spy_connect_tcp(
                self: ec._PinnedPublicIpBackend,
                host: str,
                port: int,
                timeout: float | None = None,
                local_address: str | None = None,
                socket_options: object = None,
            ) -> object:
                connect_calls.append((host, port, self._pinned_ips))
                return orig_connect_tcp(self, host, port, timeout=timeout, local_address=local_address)

            def _spy_start_tls(
                self: ec._VerifiedTlsPinStream,
                ssl_context: ssl.SSLContext,
                server_hostname: str | None = None,
                timeout: float | None = None,
            ) -> object:
                tls_sni_calls.append(server_hostname)
                return orig_start_tls(self, ssl_context, server_hostname=server_hostname, timeout=timeout)

            monkeypatch.setattr(ec._PinnedPublicIpBackend, "connect_tcp", _spy_connect_tcp)
            monkeypatch.setattr(ec._VerifiedTlsPinStream, "start_tls", _spy_start_tls)

            # 首次预检得到 93.184.216.34，随后 handle_request 时 CDN 轮换为 127.0.0.1
            pre = ec.validate_and_resolve_external_url(
                f"https://cdn.example.test:{port_good}/data.json",
                dns_resolver=_rotating_cdn_dns,
            )
            assert pre.resolved_ips == ("93.184.216.34",)

            transport_good = ec._ReadonlyHttpsGuardTransport(
                expected_host="cdn.example.test",
                expected_port=port_good,
                pinned_ips=pre.resolved_ips,
                dns_resolver=_rotating_cdn_dns,
                ssl_context=client_ssl_good,
            )

            # 仅拦截真实系统域名解析（禁止 cdn.example.test 走 OS DNS；允许传 IP 字面量直连的底层 socket 构造）
            orig_getaddrinfo = socket.getaddrinfo

            def _forbid_hostname_os_dns(
                host: bytes | str | None,
                port: bytes | str | int | None,
                family: int = 0,
                type_: int = 0,
                proto: int = 0,
                flags: int = 0,
            ) -> object:
                if isinstance(host, str) and ec._parse_ip_literal(host) is None:
                    raise AssertionError(f"建连阶段禁止触发系统 DNS 域名解析：{host}")
                return orig_getaddrinfo(host, port, family, type_, proto, flags)

            monkeypatch.setattr(socket, "getaddrinfo", _forbid_hostname_os_dns)

            with httpx.Client(transport=transport_good, follow_redirects=False, trust_env=False) as cli:
                resp = cli.get(f"https://cdn.example.test:{port_good}/data.json")
            assert resp.status_code == 200
            assert resp.json() == [{"id": 1, "ok": True}]
            assert connect_calls == [("cdn.example.test", port_good, ("127.0.0.1",))]
            assert tls_sni_calls == ["cdn.example.test"]

            # 3. 服务端证书 SAN 为 wrong.example.test 但请求主机为 cdn.example.test -> TLS 主机名验证必败
            client_ssl_bad = ssl.create_default_context(cafile=str(ca_bad))
            client_ssl_bad.minimum_version = ssl.TLSVersion.TLSv1_2
            client_ssl_bad.verify_mode = ssl.CERT_REQUIRED
            client_ssl_bad.check_hostname = True

            transport_bad = ec._ReadonlyHttpsGuardTransport(
                expected_host="cdn.example.test",
                expected_port=port_bad,
                pinned_ips=("127.0.0.1",),
                dns_resolver=lambda _h, _p: ["127.0.0.1"],
                ssl_context=client_ssl_bad,
            )
            with (
                httpx.Client(transport=transport_bad, follow_redirects=False, trust_env=False) as cli_bad,
                pytest.raises(httpx.ConnectError),
            ):
                cli_bad.get(f"https://cdn.example.test:{port_bad}/data.json")

            # 4. 重绑定到未放行私网地址 10.0.0.1 -> handle_request 立刻阻断，零连出
            transport_rebind = ec._ReadonlyHttpsGuardTransport(
                expected_host="cdn.example.test",
                expected_port=port_good,
                pinned_ips=("127.0.0.1",),
                dns_resolver=lambda _h, _p: ["10.0.0.1"],
                ssl_context=client_ssl_good,
            )
            with (
                httpx.Client(transport=transport_rebind, follow_redirects=False, trust_env=False) as cli_reb,
                pytest.raises(AppError) as reb_exc,
            ):
                cli_reb.get(f"https://cdn.example.test:{port_good}/data.json")
            assert reb_exc.value.code is ErrorCode.PERMISSION_DENIED
            assert (reb_exc.value.detail or {}).get("reason") == "ssrf_ip_forbidden"
        finally:
            srv_good.shutdown()
            srv_good.server_close()
            srv_bad.shutdown()
            srv_bad.server_close()
            th_good.join(timeout=3)
            th_bad.join(timeout=3)


# ---------------------------------------------------------------------------
# 三、BL-042：IPC 损坏与 Rust PanicException（BaseException）边界收敛
# ---------------------------------------------------------------------------


def test_bl042_pipe_read_frame_maps_corrupt_ipc_and_rust_panic_base_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pipe.read_frame 对损坏 IPC 与直接继承 BaseException 的 Polars PanicException 均确定性收敛为 LimitExceeded。"""
    # 1. 损坏的 IPC 载荷
    wire = io.BytesIO()
    writer_pipe = Pipe(io.BytesIO(), wire, incoming=1024 * 1024, outgoing=1024 * 1024)
    writer_pipe.send(b"not-a-valid-arrow-ipc-payload")
    reader_pipe = Pipe(io.BytesIO(wire.getvalue()), io.BytesIO(), incoming=1024 * 1024, outgoing=1024 * 1024)
    with pytest.raises(LimitExceeded, match="分析数据帧格式或声明长度不符合要求"):
        reader_pipe.read_frame(rows=100)

    # 2. 合成直接继承 BaseException（非 Exception）的 Rust PanicException
    class _SyntheticPanic(BaseException):
        pass

    _SyntheticPanic.__name__ = "PanicException"
    assert not issubclass(_SyntheticPanic, Exception)

    valid_wire = io.BytesIO()
    w2 = Pipe(io.BytesIO(), valid_wire, incoming=1024 * 1024, outgoing=1024 * 1024)
    w2.write_frame(pl.DataFrame({"x": [1, 2]}), rows=100)

    monkeypatch.setattr(pl.exceptions, "PanicException", _SyntheticPanic, raising=False)
    monkeypatch.setattr(pl, "read_ipc_stream", lambda *_a, **_kw: (_ for _ in ()).throw(_SyntheticPanic("rust panic")))

    r2 = Pipe(io.BytesIO(valid_wire.getvalue()), io.BytesIO(), incoming=1024 * 1024, outgoing=1024 * 1024)
    with pytest.raises(LimitExceeded):
        r2.read_frame(rows=100)


def test_bl042_worker_maps_rust_panic_base_exception_to_exit_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """隔离工作进程捕获 Polars Rust PanicException（BaseException）必须以 Exit.LIMIT 退出而非崩溃失控。"""
    from app.engine.analytics import isolation as analytics_isolation
    from app.engine.analytics import python_sandbox

    class _SyntheticPanic(BaseException):
        pass

    _SyntheticPanic.__name__ = "PanicException"
    assert not issubclass(_SyntheticPanic, Exception)

    class _ExitCaptured(BaseException):
        def __init__(self, code: int) -> None:
            self.code = code

    def _fake_exit(code: int) -> None:
        raise _ExitCaptured(code)

    dummy_pipe = Pipe(io.BytesIO(), io.BytesIO(), incoming=1024 * 1024, outgoing=1024 * 1024)
    monkeypatch.setattr(sys, "argv", ["worker.py", "python"])
    monkeypatch.setattr(analytics_isolation, "restrict", lambda: dummy_pipe)
    monkeypatch.setattr(pl.exceptions, "PanicException", _SyntheticPanic, raising=False)
    monkeypatch.setattr(python_sandbox, "worker", lambda _p: (_ for _ in ()).throw(_SyntheticPanic("rust panic")))
    monkeypatch.setattr(os, "_exit", _fake_exit)

    with pytest.raises(_ExitCaptured) as cap:
        analytics_worker.main()
    assert cap.value.code == Exit.LIMIT


# ---------------------------------------------------------------------------
# 四、BL-020：AssetCapabilities 去别名、项目角色硬上限与再分享防间接续权单测
# ---------------------------------------------------------------------------


def test_bl020_asset_capabilities_no_legacy_can_read_alias_and_project_ceiling() -> None:
    """验证 ADR 0012 移除 can_read 别名，且项目角色硬上限严禁被叠加内部分享越权。"""
    assert not hasattr(AssetCapabilities, "can_read")

    # 1. 项目内降级 viewer（via_project_role=True）：即使叠加 full internal share 也绝不越过 viewer 上限
    viewer_base = AssetCapabilities(
        can_view=True,
        can_interact=True,
        can_run=False,
        can_edit=False,
        can_export=False,
        can_reshare=False,
        is_owner=False,
        via_manage_permission=False,
        via_project_role=True,
        via_internal_share=False,
    )
    full_share = AssetCapabilities(
        can_view=True,
        can_interact=True,
        can_run=True,
        can_edit=True,
        can_export=True,
        can_reshare=True,
        is_owner=False,
        via_manage_permission=False,
        via_project_role=False,
        via_internal_share=True,
    )
    merged_viewer = merge_capabilities(viewer_base, full_share, project_archived=False)
    assert merged_viewer.can_view is True
    assert merged_viewer.can_run is False
    assert merged_viewer.can_edit is False
    assert merged_viewer.can_export is False
    assert merged_viewer.can_reshare is False
    assert merged_viewer.via_project_role is True
    assert merged_viewer.via_internal_share is False

    # 2. 非项目成员跨项目显式内部分享：活跃项目放行；归档项目强制剥离 can_edit 与 can_reshare
    active_cross = merge_capabilities(DENIED_ASSET_CAPABILITIES, full_share, project_archived=False)
    assert active_cross.can_view is True
    assert active_cross.can_run is True
    assert active_cross.can_edit is True
    assert active_cross.can_export is True
    assert active_cross.can_reshare is True
    assert active_cross.via_internal_share is True

    archived_cross = merge_capabilities(DENIED_ASSET_CAPABILITIES, full_share, project_archived=True)
    assert archived_cross.can_view is True
    assert archived_cross.can_run is True
    assert archived_cross.can_export is True
    assert archived_cross.can_edit is False
    assert archived_cross.can_reshare is False


def test_bl020_validate_reshare_mutation_blocks_direct_and_indirect_self_persistence() -> None:
    """非所有者再分享者严禁向本人或本人所属部门/祖先部门/角色/项目授权，严禁超上限或改动他人条目。"""
    owner_id = uuid4()
    resharer_id = uuid4()
    other_emp_id = uuid4()
    own_dept_id = uuid4()
    ancestor_dept_id = uuid4()
    own_role_id = uuid4()
    own_project_id = uuid4()
    other_project_id = uuid4()

    memberships = SubjectMemberships(
        employee_id=resharer_id,
        direct_depts=frozenset({own_dept_id}),
        ancestor_depts=frozenset({own_dept_id, ancestor_dept_id}),
        active_role_ids=frozenset({own_role_id}),
        accessible_project_ids=frozenset({own_project_id}),
    )
    resharer_caps = AssetCapabilities(
        can_view=True,
        can_interact=True,
        can_run=True,
        can_edit=False,
        can_export=False,
        can_reshare=True,
        is_owner=False,
        via_manage_permission=False,
        via_project_role=False,
        via_internal_share=True,
    )
    existing_owner_row = AnalysisAssetShare(
        id=uuid4(),
        asset_type=AnalysisShareAssetType.CANVAS.value,
        asset_id=uuid4(),
        grantee_type=AnalysisShareGranteeType.EMPLOYEE.value,
        grantee_id=resharer_id,
        include_descendants=False,
        can_view=True,
        can_interact=True,
        can_run=True,
        can_edit=False,
        can_export=False,
        can_reshare=True,
        granted_by_employee_id=owner_id,
        granted_at=dt.datetime.now(dt.UTC),
        updated_at=dt.datetime.now(dt.UTC),
    )
    owner_spec = AssetShareSpec(
        grantee_type=AnalysisShareGranteeType.EMPLOYEE,
        grantee_id=resharer_id,
        include_descendants=False,
        can_view=True,
        can_interact=True,
        can_run=True,
        can_edit=False,
        can_export=False,
        can_reshare=True,
    )

    # 1. 篡改或删除所有者条目 -> 403 cannot_modify_other_granter_share
    with pytest.raises(AppError) as mod_exc:
        validate_reshare_mutation(
            caller_employee_id=resharer_id,
            caller_caps=resharer_caps,
            caller_memberships=memberships,
            can_manage_all_entries=False,
            existing_rows=[existing_owner_row],
            incoming_specs=[],
        )
    assert (mod_exc.value.detail or {}).get("reason") == "cannot_modify_other_granter_share"

    # 2. 间接自我续权：向自己所属直接部门、含下级祖先部门、生效角色、可达项目新增分享 -> 全拒
    indirect_targets = [
        AssetShareSpec(grantee_type=AnalysisShareGranteeType.DEPARTMENT, grantee_id=own_dept_id),
        AssetShareSpec(
            grantee_type=AnalysisShareGranteeType.DEPARTMENT, grantee_id=ancestor_dept_id, include_descendants=True
        ),
        AssetShareSpec(grantee_type=AnalysisShareGranteeType.ROLE, grantee_id=own_role_id),
        AssetShareSpec(grantee_type=AnalysisShareGranteeType.PROJECT, grantee_id=own_project_id),
    ]
    for bad_spec in indirect_targets:
        with pytest.raises(AppError) as self_exc:
            validate_reshare_mutation(
                caller_employee_id=resharer_id,
                caller_caps=resharer_caps,
                caller_memberships=memberships,
                can_manage_all_entries=False,
                existing_rows=[existing_owner_row],
                incoming_specs=[owner_spec, bad_spec],
            )
        assert (self_exc.value.detail or {}).get("reason") == "cannot_grant_self_or_own_group"

    # 3. 超出自身能力上限（试图授予 can_export=True）-> 403 reshare_exceeds_own_capabilities
    with pytest.raises(AppError) as ceil_exc:
        validate_reshare_mutation(
            caller_employee_id=resharer_id,
            caller_caps=resharer_caps,
            caller_memberships=memberships,
            can_manage_all_entries=False,
            existing_rows=[existing_owner_row],
            incoming_specs=[
                owner_spec,
                AssetShareSpec(
                    grantee_type=AnalysisShareGranteeType.EMPLOYEE,
                    grantee_id=other_emp_id,
                    can_view=True,
                    can_export=True,
                ),
            ],
        )
    assert (ceil_exc.value.detail or {}).get("reason") == "reshare_exceeds_own_capabilities"

    # 4. 合法范围内向无关员工与无关项目再分享 -> 通过
    ok_specs = validate_reshare_mutation(
        caller_employee_id=resharer_id,
        caller_caps=resharer_caps,
        caller_memberships=memberships,
        can_manage_all_entries=False,
        existing_rows=[existing_owner_row],
        incoming_specs=[
            owner_spec,
            AssetShareSpec(
                grantee_type=AnalysisShareGranteeType.EMPLOYEE,
                grantee_id=other_emp_id,
                can_view=True,
                can_interact=True,
                can_run=True,
            ),
            AssetShareSpec(
                grantee_type=AnalysisShareGranteeType.PROJECT,
                grantee_id=other_project_id,
                can_view=True,
                can_interact=True,
            ),
        ],
    )
    assert len(ok_specs) == 3
