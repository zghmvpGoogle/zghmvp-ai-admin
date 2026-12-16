"""Nginx 的 X-Request-ID 白名单正则与外链反代脱敏/受控嵌入配置守卫（含可选真容器端到端验证）。"""

import http.server
import re
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from app.core.request_id import resolve_request_id

REPO_ROOT = Path(__file__).resolve().parents[3]
NGINX_IMAGE = "nginx:1.28.3-alpine"


@pytest.fixture(scope="module")
def nginx_request_id_re() -> re.Pattern[str]:
    nginx_conf = (REPO_ROOT / "deploy" / "nginx" / "nginx.conf").read_text(encoding="utf-8")
    match = re.search(
        r'map\s+\$http_x_request_id\s+\$req_id\s*\{[^;]*default\s+\$request_id;\s*"~([^"]+)"\s+\$http_x_request_id;',
        nginx_conf,
        re.DOTALL,
    )
    assert match is not None, "未找到 Nginx X-Request-ID 白名单正则"
    return re.compile(match.group(1))


@pytest.mark.parametrize("request_id", ["req-20261208-0001", "trace.abc_123:span-9", "A" * 128])
def test_valid_request_id_passes_through_nginx_and_backend(
    nginx_request_id_re: re.Pattern[str], request_id: str
) -> None:
    assert nginx_request_id_re.fullmatch(request_id) is not None
    assert resolve_request_id(request_id) == request_id


@pytest.mark.parametrize(
    "request_id",
    [
        "",
        "A" * 129,
        "bad id with spaces",
        'inject","status":200',
        "bad\r\nheader",
        "中文请求号",
        "req/slash/not/allowed",
    ],
)
def test_invalid_request_id_is_rejected_by_nginx_and_regenerated_by_backend(
    nginx_request_id_re: re.Pattern[str], request_id: str
) -> None:
    assert nginx_request_id_re.fullmatch(request_id) is None
    generated = resolve_request_id(request_id)
    assert generated != request_id
    assert nginx_request_id_re.fullmatch(generated) is not None


def test_nginx_logged_uri_map_uses_named_captures_and_redacts_public_share_tokens() -> None:
    """守卫 Nginx 访问日志脱敏配置：禁止非法的 ${数字} 位置捕获语法，并验证外链路径脱敏规则生效。"""
    nginx_conf = (REPO_ROOT / "deploy" / "nginx" / "nginx.conf").read_text(encoding="utf-8")
    active_conf = "\n".join(line for line in nginx_conf.splitlines() if not line.lstrip().startswith("#"))

    # Nginx 仅支持不带花括号的 $1-$9 或具名捕获 ${name}；非注释指令中的 ${数字} 会导致 nginx -t 报错无法启动
    assert re.search(r"\$\{\d+\}", active_conf) is None, "nginx.conf 禁止出现 ${数字} 语法，请改用具名捕获组"
    assert '"uri":"$logged_uri"' in active_conf

    map_match = re.search(r"map\s+\$uri\s+\$logged_uri\s*\{(?P<body>.*?)\n\s*\}", active_conf, re.DOTALL)
    assert map_match is not None, "未找到 Nginx map $uri $logged_uri 脱敏配置"
    body = map_match.group("body")

    patterns = re.findall(r'"~([^"]+)"\s+"(\$\{[A-Za-z_][A-Za-z0-9_]*\}\[REDACTED\])";', body)
    assert len(patterns) >= 2, "map $uri $logged_uri 至少应覆盖公开外链 API 与页面两条脱敏规则"

    compiled = [(re.compile(raw_pat.replace("(?<", "(?P<")), replacement) for raw_pat, replacement in patterns]

    def _simulate_logged_uri(uri: str) -> str:
        for regex, replacement in compiled:
            m = regex.search(uri)
            if m is not None:
                out = replacement
                for name, value in m.groupdict().items():
                    out = out.replace(f"${{{name}}}", value or "")
                return out
        return uri

    token = "shr_AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"
    assert _simulate_logged_uri(f"/api/v1/public/analysis-shares/demo/{token}") == (
        "/api/v1/public/analysis-shares/demo/[REDACTED]"
    )
    assert _simulate_logged_uri(f"/share/demo/{token}") == "/share/demo/[REDACTED]"
    # 不得误伤租户态外链管理路径
    mgmt_uri = "/api/v1/tenant/analysis/share-links/11111111-1111-1111-1111-111111111111/revoke"
    assert _simulate_logged_uri(mgmt_uri) == mgmt_uri


def test_nginx_site_template_protects_share_error_logs_and_dynamic_embed_headers() -> None:
    """静态守卫：外链 API 与 HTML 导航页均抑制明文令牌 error_log，并经 auth_request 动态下发受控嵌入头。"""
    tpl = (REPO_ROOT / "deploy" / "nginx" / "templates" / "default.conf.template").read_text(encoding="utf-8")
    active = "\n".join(line for line in tpl.splitlines() if not line.lstrip().startswith("#"))

    for required in (
        "map $share_frame_ancestors $effective_share_frame_ancestors {",
        "map $effective_share_frame_ancestors $effective_share_xfo {",
        "map $arg_embed $req_share_embed_flag {",
        "location = /api/v1/public/analysis-shares/embed-policy {",
        "location = /api/v1/public/analysis-shares/embed-policy/ {",
        "location = /_internal/share_embed_policy {",
        "location ^~ /api/v1/public/analysis-shares/ {",
        'location ~ "^/share/(?<share_tenant>[A-Za-z0-9_-]{1,32})/(?<share_token>[A-Za-z0-9_-]{1,256})/?$" {',
        "location /share/ {",
        "location @share_html_deny {",
        "set $req_share_embed $req_share_embed_flag;",
        "auth_request /_internal/share_embed_policy;",
        "auth_request_set $share_frame_ancestors $upstream_http_x_share_frame_ancestors;",
        "add_header X-Frame-Options $effective_share_xfo always;",
        'add_header Referrer-Policy "no-referrer" always;',
        "frame-ancestors $effective_share_frame_ancestors",
        "error_log /dev/null emerg;",
    ):
        assert required in active, f"Nginx 站点模板缺失外链安全/嵌入必选项：{required}"

    # 外链 API location 严禁 include 全局 security_headers.conf（避免重复/覆盖后端动态 CSP 与 Referrer-Policy）
    api_share_block = active.split("location ^~ /api/v1/public/analysis-shares/ {", 1)[1].split("location /api/ {", 1)[
        0
    ]
    assert "security_headers.conf" not in api_share_block
    assert "error_log /dev/null emerg;" in api_share_block

    # 禁止写 location ^~ /share/（会抢占正则 location ~ ^/share/... 导致动态嵌入失效）
    assert "location ^~ /share/" not in active


def _docker_nginx_available() -> bool:
    if shutil.which("docker") is None or shutil.which("openssl") is None:
        return False
    check = subprocess.run(
        ["docker", "image", "inspect", NGINX_IMAGE],
        capture_output=True,
        text=True,
    )
    return check.returncode == 0


def test_nginx_container_share_log_redaction_and_dynamic_embed_headers() -> None:
    """真容器验证（nginx:1.28.3-alpine）：200/429/502/504 双日志零明文令牌 + HTML 导航动态受控嵌入头。"""
    if not _docker_nginx_available():
        pytest.skip(f"本机未安装 Docker 或 {NGINX_IMAGE} 镜像，跳过容器级验证")

    token = "shr_UnitNginxContainerProbeToken9876543210"
    tmp = Path(tempfile.mkdtemp(prefix="nginx_p4_unit_"))
    srv: http.server.ThreadingHTTPServer | None = None
    proc: subprocess.Popen[str] | None = None
    try:
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-keyout",
                str(tmp / "tls.key"),
                "-out",
                str(tmp / "tls.crt"),
                "-days",
                "1",
                "-subj",
                "/CN=localhost",
            ],
            check=True,
            capture_output=True,
        )
        (tmp / "html").mkdir()
        (tmp / "html" / "index.html").write_text("<!doctype html><title>SPA</title>", encoding="utf-8")
        (tmp / "maintenance").mkdir()
        shutil.copy(REPO_ROOT / "deploy/nginx/maintenance.html", tmp / "maintenance/maintenance.html")
        (tmp / "runtime").mkdir()

        # 1. 验证主配置 nginx.conf 独立挂载最小 server 时 nginx -t 通过（无未定义变量）
        (tmp / "min.conf").write_text("server { listen 8080; location / { return 200 ok; } }\n", encoding="utf-8")
        min_check = subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "--network",
                "none",
                "-v",
                f"{REPO_ROOT}/deploy/nginx/nginx.conf:/etc/nginx/nginx.conf:ro",
                "-v",
                f"{tmp}/min.conf:/tmp/nginx/conf.d/default.conf:ro",
                NGINX_IMAGE,
                "sh",
                "-c",
                "mkdir -p /tmp/nginx/client_temp /tmp/nginx/proxy_temp /tmp/nginx/fastcgi_temp "
                "/tmp/nginx/uwsgi_temp /tmp/nginx/scgi_temp && nginx -t",
            ],
            capture_output=True,
            text=True,
        )
        assert min_check.returncode == 0, min_check.stderr

        # 2. 启动本机模拟上游（同时承载 /embed-policy 与公开 API，并记录全部子请求原始头用于反 CRLF 注入断言）
        upstream_mode = {"mode": "ok"}
        embed_policy_requests: list[list[tuple[str, str]]] = []

        class _MockUpstream(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def do_GET(self) -> None:
                if self.path.startswith("/api/v1/public/analysis-shares/embed-policy"):
                    embed_policy_requests.append(list(self.headers.items()))
                    if upstream_mode["mode"] == "down":
                        self.send_response(502)
                        self.end_headers()
                        return
                    emb = (self.headers.get("X-Share-Embed") or "").lower() == "true"
                    parent_ref = self.headers.get("X-Share-Parent-Referer") or ""
                    if emb and self.headers.get("X-Share-Token") == token and "evil.example.com" not in parent_ref:
                        self.send_response(204)
                        self.send_header("X-Share-Frame-Ancestors", "https://portal.example.com")
                        self.send_header("X-Share-Frame-Options", "ALLOW_CSP_ONLY")
                        self.send_header("Cache-Control", "no-store")
                        self.end_headers()
                    else:
                        self.send_response(204)
                        self.send_header("X-Share-Frame-Ancestors", "'none'")
                        self.send_header("X-Share-Frame-Options", "DENY")
                        self.send_header("Cache-Control", "no-store")
                        self.end_headers()
                    return

                if upstream_mode["mode"] == "timeout":
                    time.sleep(2.2)
                    return

                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("X-Content-Type-Options", "nosniff")
                if "embed=true" in self.path:
                    self.send_header(
                        "Content-Security-Policy",
                        "default-src 'none'; frame-ancestors https://portal.example.com",
                    )
                else:
                    self.send_header("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'")
                    self.send_header("X-Frame-Options", "DENY")
                self.end_headers()
                self.wfile.write(b'{"ok":true}')

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockUpstream)
        up_port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()

        with socket.socket() as dead_sock:
            dead_sock.bind(("127.0.0.1", 0))
            dead_port = dead_sock.getsockname()[1]

        raw_tpl = (REPO_ROOT / "deploy/nginx/templates/default.conf.template").read_text(encoding="utf-8")
        rendered = (
            raw_tpl.replace("${PUBLIC_HOSTNAME}", "localhost")
            .replace("${GLITCHTIP_FRONTEND_PROJECT_ID}", "1")
            .replace("server web:8000;", f"server host.docker.internal:{up_port};")
            .replace("server glitchtip:8000;", f"server host.docker.internal:{dead_port};")
            .replace("proxy_read_timeout 120s;", "proxy_read_timeout 1s;")
        )
        (tmp / "default.conf").write_text(rendered, encoding="utf-8")

        with socket.socket() as port_sock:
            port_sock.bind(("127.0.0.1", 0))
            https_port = port_sock.getsockname()[1]

        proc = subprocess.Popen(
            [
                "docker",
                "run",
                "--rm",
                "-p",
                f"127.0.0.1:{https_port}:443",
                "--add-host=host.docker.internal:host-gateway",
                "-v",
                f"{REPO_ROOT}/deploy/nginx/nginx.conf:/etc/nginx/nginx.conf:ro",
                "-v",
                f"{REPO_ROOT}/deploy/nginx/security_headers.conf:/etc/nginx/security_headers.conf:ro",
                "-v",
                f"{tmp}/default.conf:/tmp/nginx/conf.d/default.conf:ro",
                "-v",
                f"{tmp}/tls.crt:/etc/nginx/certs/tls.crt:ro",
                "-v",
                f"{tmp}/tls.key:/etc/nginx/certs/tls.key:ro",
                "-v",
                f"{tmp}/html:/usr/share/nginx/html:ro",
                "-v",
                f"{tmp}/maintenance:/etc/nginx/maintenance:ro",
                "-v",
                f"{tmp}/runtime:/etc/nginx/runtime:ro",
                NGINX_IMAGE,
                "sh",
                "-c",
                "mkdir -p /tmp/nginx/client_temp /tmp/nginx/proxy_temp /tmp/nginx/fastcgi_temp "
                "/tmp/nginx/uwsgi_temp /tmp/nginx/scgi_temp && nginx -t && exec nginx -g 'daemon off;'",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        ssl_ctx = ssl._create_unverified_context()

        def _fetch(path: str, headers: dict[str, str] | None = None) -> tuple[int, list[tuple[str, str]], str]:
            req = urllib.request.Request(f"https://127.0.0.1:{https_port}{path}", headers=headers or {})
            try:
                with urllib.request.urlopen(req, context=ssl_ctx, timeout=5) as resp:
                    return resp.status, list(resp.headers.items()), resp.read().decode("utf-8", errors="ignore")
            except urllib.error.HTTPError as err:
                return err.code, list(err.headers.items()), err.read().decode("utf-8", errors="ignore")

        for _ in range(40):
            try:
                st, _, _ = _fetch("/api/v1/public/analysis-shares/embed-policy")
                if st == 404:
                    break
            except Exception:
                time.sleep(0.2)
        else:
            proc.terminate()
            out, err = proc.communicate(timeout=5)
            proc = None
            pytest.fail(f"nginx:1.28.3-alpine 未能在预期时间内就绪：\nSTDOUT={out}\nSTDERR={err}")

        # 外部直调 embed-policy（含尾部斜杠变体）均必须 404
        for blocked_path in (
            "/api/v1/public/analysis-shares/embed-policy",
            "/api/v1/public/analysis-shares/embed-policy/",
        ):
            st, _, _ = _fetch(blocked_path)
            assert st == 404

        # 反 CRLF / 空字节 / 空格头注入回归：解码后含 %0d%0a、%00、%20 的 /share/ 路径不得触发 auth_request 且一律 DENY
        policy_count_before_crlf = len(embed_policy_requests)
        for malicious_path in (
            f"/share/abc/{token}%0d%0aX-Forwarded-For:%201.2.3.4%0d%0aX-Injected:%20yes?embed=true",
            f"/share/abc%0d%0aX-Injected:%20yes/{token}?embed=true",
            f"/share/abc/{token}%00injected?embed=true",
            f"/share/abc/{token}%20extra?embed=true",
        ):
            st, hdrs, _ = _fetch(malicious_path)
            assert st in {200, 400}
            if st == 200:
                assert [v for k, v in hdrs if k.lower() == "x-frame-options"] == ["DENY"]
                csp = [v for k, v in hdrs if k.lower() == "content-security-policy"]
                assert len(csp) == 1
                assert "frame-ancestors 'none'" in csp[0]
        assert len(embed_policy_requests) == policy_count_before_crlf, "含非法字符的 /share/ 请求不得触发 auth_request"
        for req_hdr_list in embed_policy_requests:
            assert all(k.lower() != "x-injected" for k, _ in req_hdr_list)

        # 允许白名单嵌入的 HTML 导航页：唯一 CSP 含白名单、无 X-Frame-Options、no-referrer、no-store
        st, hdrs, body = _fetch(f"/share/abc/{token}?embed=true", {"Referer": "https://portal.example.com/page"})
        assert st == 200
        assert "<title>SPA</title>" in body
        assert [v for k, v in hdrs if k.lower() == "x-frame-options"] == []
        csp = [v for k, v in hdrs if k.lower() == "content-security-policy"]
        assert len(csp) == 1
        assert "frame-ancestors https://portal.example.com" in csp[0]
        assert [v for k, v in hdrs if k.lower() == "referrer-policy"] == ["no-referrer"]
        assert [v for k, v in hdrs if k.lower() == "cache-control"] == ["no-store"]

        # 普通链接（非嵌入）与非白名单父站 Referer 均强制 DENY + frame-ancestors 'none'
        for path, req_hdrs in (
            (f"/share/abc/{token}", {}),
            (f"/share/abc/{token}?embed=true", {"Referer": "https://evil.example.com/x"}),
        ):
            st, hdrs, _ = _fetch(path, req_hdrs)
            assert st == 200
            assert [v for k, v in hdrs if k.lower() == "x-frame-options"] == ["DENY"]
            csp = [v for k, v in hdrs if k.lower() == "content-security-policy"]
            assert len(csp) == 1
            assert "frame-ancestors 'none'" in csp[0]

        # 公开外链 API 响应头无重复/覆盖
        st, hdrs, _ = _fetch(f"/api/v1/public/analysis-shares/abc/{token}?embed=true", {"X-Request-ID": "req-ok-200"})
        assert st == 200
        assert [v for k, v in hdrs if k.lower() == "content-security-policy"] == [
            "default-src 'none'; frame-ancestors https://portal.example.com"
        ]
        assert [v for k, v in hdrs if k.lower() == "x-frame-options"] == []
        assert [v for k, v in hdrs if k.lower() == "referrer-policy"] == ["no-referrer"]
        assert [v for k, v in hdrs if k.lower() == "cache-control"] == ["no-store"]

        # 504 上游超时
        upstream_mode["mode"] = "timeout"
        st, _, _ = _fetch(f"/api/v1/public/analysis-shares/abc/{token}", {"X-Request-ID": "req-to-504"})
        assert st == 504
        upstream_mode["mode"] = "ok"

        # 502 上游拒绝连接（含 API 502 与 HTML auth_request 502 fail-closed）
        srv.shutdown()
        srv.server_close()
        srv = None
        st, _, _ = _fetch(f"/api/v1/public/analysis-shares/abc/{token}", {"X-Request-ID": "req-ref-502"})
        assert st == 502
        st, hdrs, _ = _fetch(f"/share/abc/{token}?embed=true", {"X-Request-ID": "req-html-502"})
        assert st == 200
        assert [v for k, v in hdrs if k.lower() == "x-frame-options"] == ["DENY"]
        assert "frame-ancestors 'none'" in next(v for k, v in hdrs if k.lower() == "content-security-policy")

        # 429 限流
        hit_429 = False
        for i in range(60):
            st, _, _ = _fetch(f"/api/v1/public/analysis-shares/abc/{token}", {"X-Request-ID": f"req-rl-{i}"})
            if st == 429:
                hit_429 = True
                break
        assert hit_429

        proc.terminate()
        stdout, stderr = proc.communicate(timeout=10)
        proc = None
        assert token not in stdout, f"stdout 泄露明文令牌：\n{stdout}"
        assert token not in stderr, f"stderr 泄露明文令牌：\n{stderr}"
        assert "/api/v1/public/analysis-shares/abc/[REDACTED]" in stdout
        assert "req-ok-200" in stdout
        assert "req-to-504" in stdout
        assert "req-ref-502" in stdout
        assert '"status":502' in stdout
        assert '"status":504' in stdout
        assert '"status":429' in stdout
    finally:
        if proc is not None:
            proc.terminate()
            proc.wait(timeout=10)
        if srv is not None:
            srv.shutdown()
            srv.server_close()
        shutil.rmtree(tmp, ignore_errors=True)
