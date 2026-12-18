"""运维安全基线架构守卫测试（A1 / A2 / A4 / 部署防密钥扫描 / 单一 PII 正则来源）。"""

import ast
import re
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
BACKEND_APP_DIR = REPO_ROOT / "backend" / "app"
DEPLOY_DIR = REPO_ROOT / "deploy"

# 允许直接持有迁移账号引擎的唯一包（app/tenancy）
_MIGRATION_ENGINE_CALL_NAMES = frozenset({"create_migration_async_engine", "create_migration_sync_engine"})
_MIGRATION_ENGINE_ALLOWED_FILES = frozenset(
    {
        "tenancy/migration_engine.py",
        "tenancy/database.py",
        "tenancy/migrator.py",
        "tenancy/backup.py",
        "tenancy/__init__.py",
    }
)

# 禁止在 app/core/redaction.py 之外定义用于文本脱敏的 PII 扫描正则
_FORBIDDEN_PII_REGEX_SNIPPETS = (
    "1[3-9]\\d{9}",
    "[1-9]\\d{5}(?:19|20)",
    "def passes_luhn",
    "def _passes_luhn",
)

# 部署目录疑似真实密钥字面量扫描（只允许 ${VAR}、/run/secrets/...、CHANGE_ME 与示例占位）
_SUSPICIOUS_SECRET_PATTERNS = (
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    re.compile(r"(?<![A-Za-z0-9_-])(?:sk|pk|ghp|gho|glpat|xox[baprs])-[A-Za-z0-9._-]{12,}"),
    re.compile(r"postgresql(?:\+psycopg)?://[^:\s$]+:(?!CHANGE_ME)[^@\s$]{6,}@"),
)


def test_migration_engine_confined_to_app_tenancy() -> None:
    """架构守卫：迁移账号引擎工厂只允许在 app/tenancy 内导入或调用。"""
    violations: list[str] = []
    for py_file in sorted(BACKEND_APP_DIR.rglob("*.py")):
        rel = py_file.relative_to(BACKEND_APP_DIR).as_posix()
        if rel in _MIGRATION_ENGINE_ALLOWED_FILES:
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                if node.module and "migration_engine" in node.module:
                    violations.extend(
                        f"{rel}:{node.lineno} 禁止导入 {alias.name}"
                        for alias in node.names
                        if alias.name in _MIGRATION_ENGINE_CALL_NAMES
                    )
            elif isinstance(node, ast.Name) and node.id in _MIGRATION_ENGINE_CALL_NAMES:
                violations.append(f"{rel}:{node.lineno} 禁止引用 {node.id}")
            elif isinstance(node, ast.Attribute) and node.attr in _MIGRATION_ENGINE_CALL_NAMES:
                violations.append(f"{rel}:{node.lineno} 禁止调用 {node.attr}")
    assert violations == []


def test_pii_redaction_regexes_defined_only_in_core_redaction() -> None:
    """架构守卫：PII 脱敏正则与 Luhn 校验只允许定义在 app/core/redaction.py 中。"""
    violations: list[str] = []
    for py_file in sorted(BACKEND_APP_DIR.rglob("*.py")):
        rel = py_file.relative_to(BACKEND_APP_DIR).as_posix()
        if rel == "core/redaction.py":
            continue
        content = py_file.read_text(encoding="utf-8")
        violations.extend(
            f"{rel} 包含重复 PII 脱敏模式 {snippet!r}"
            for snippet in _FORBIDDEN_PII_REGEX_SNIPPETS
            if snippet in content
        )
    assert violations == []


def test_app_ops_does_not_import_app_modules() -> None:
    """架构守卫：底座层 app/ops 严禁反向导入 app/modules。"""
    ops_dir = BACKEND_APP_DIR / "ops"
    violations: list[str] = []
    for py_file in sorted(ops_dir.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("app.modules"):
                violations.append(f"{py_file.name}:{node.lineno} 导入了 {node.module}")
            elif isinstance(node, ast.Import):
                violations.extend(
                    f"{py_file.name}:{node.lineno} 导入了 {alias.name}"
                    for alias in node.names
                    if alias.name.startswith("app.modules")
                )
    assert violations == []


def test_deploy_directory_contains_no_real_secret_literals() -> None:
    """安全守卫：deploy/ 下所有模板与脚本不得包含任何真实私钥、API Key 或明文数据库口令。"""
    violations: list[str] = []
    for file_path in sorted(DEPLOY_DIR.rglob("*")):
        if not file_path.is_file():
            continue
        # 跳过真实运行期挂载（已 gitignore）
        rel = file_path.relative_to(DEPLOY_DIR).as_posix()
        if rel.startswith("secrets/") and rel != "secrets/.gitkeep":
            continue
        if rel == ".env.production":
            continue
        text_content = file_path.read_text(encoding="utf-8", errors="ignore")
        for pattern in _SUSPICIOUS_SECRET_PATTERNS:
            match = pattern.search(text_content)
            if match is not None:
                violations.append(f"deploy/{rel} 命中疑似真实密钥片段：{match.group(0)[:24]}...")
    assert violations == []


def test_compose_production_security_baseline() -> None:
    """A1 / 安全编排静态守卫：web 无迁移账号与备份卷、backend 网络 internal、全服务只读与最小权限。"""
    compose = yaml.safe_load((DEPLOY_DIR / "compose.yaml").read_text(encoding="utf-8"))
    services = compose["services"]
    networks = compose["networks"]

    # 1. backend 网络必须 internal: true
    assert networks["backend"].get("internal") is True

    # 2. web 服务绝不持有 MIGRATION_DATABASE_URL 或 BACKUP_ROOT
    web = services["web"]
    web_env = web.get("environment", {})
    assert "MIGRATION_DATABASE_URL" not in web_env
    assert "MIGRATION_DATABASE_URL_FILE" not in web_env
    assert "BACKUP_ROOT" not in web_env
    assert "migration_database_url" not in (web.get("secrets") or [])
    for vol in web.get("volumes") or []:
        assert "backups" not in str(vol)

    # 3. worker 与 ops 具备迁移账号 secret 与 BACKUP_ROOT
    for svc_name in ("worker", "ops"):
        svc = services[svc_name]
        assert "MIGRATION_DATABASE_URL_FILE" in svc["environment"]
        assert svc["environment"]["BACKUP_ROOT"] == "/var/lib/zghmvp/backups"
        assert "migration_database_url" in svc["secrets"]

    # 4. 独立只读无外网 renderer Sidecar 与专属内部 render 网络安全隔离守卫（BL-030 / ADR 0025）
    assert "render" in networks, "deploy/compose.yaml 必须声明专属内部网络 render"
    assert networks["render"].get("internal") is True, "render 网络必须开启 internal: true"
    assert "renderer" in services, "deploy/compose.yaml 必须声明独立只读无外网 renderer 服务"
    renderer = services["renderer"]
    assert renderer.get("networks") == ["render"], (
        "renderer 只能加入专属 internal:true 的 render 网络，严禁接入 backend/egress/edge"
    )
    assert not renderer.get("secrets"), "renderer 禁止挂载任何业务密钥"
    assert not renderer.get("volumes"), "renderer 禁止挂载任何持久化数据卷"
    assert not renderer.get("extra_hosts"), "renderer 禁止配置任何出网代理 hosts"
    assert not renderer.get("ports"), "renderer 禁止暴露任何宿主机端口"
    assert web_env.get("RENDERER_SERVICE_URL") == "http://renderer:8090"
    assert services["worker"]["environment"].get("RENDERER_SERVICE_URL") == "http://renderer:8090"
    assert "render" in (web.get("networks") or [])
    assert "render" in (services["worker"].get("networks") or [])
    for isolated_svc in ("postgres", "egress", "nginx", "glitchtip", "glitchtip-valkey", "ops"):
        svc_nets = services[isolated_svc].get("networks") or []
        net_names = list(svc_nets.keys()) if isinstance(svc_nets, dict) else list(svc_nets)
        assert "render" not in net_names, f"{isolated_svc} 不应加入专属 render 网络"
        assert "renderer" not in (services[isolated_svc].get("depends_on") or {}), f"{isolated_svc} 不应依赖 renderer"

    # 5. 全部服务启用 read_only、no-new-privileges、cap_drop: [ALL] 与 mem_limit
    for svc_name, svc in services.items():
        assert svc.get("read_only") is True, f"{svc_name} 必须开启 read_only"
        assert "no-new-privileges:true" in (svc.get("security_opt") or []), f"{svc_name} 缺少 no-new-privileges"
        assert "ALL" in (svc.get("cap_drop") or []), f"{svc_name} 缺少 cap_drop: ALL"
        assert svc.get("mem_limit"), f"{svc_name} 缺少 mem_limit"
        if svc_name != "ops":
            assert svc.get("healthcheck"), f"{svc_name} 缺少 healthcheck"


def test_nginx_templates_enforce_security_headers_csp_ratelimit_and_internal_files() -> None:
    """A4：Nginx 配置模板涵盖全部安全头、严格 CSP、限流、.map 404、内部下载位置、SSE 不缓冲与同源无 CORS。"""
    nginx_conf = (DEPLOY_DIR / "nginx" / "nginx.conf").read_text(encoding="utf-8")
    sec_headers = (DEPLOY_DIR / "nginx" / "security_headers.conf").read_text(encoding="utf-8")
    site_tpl = (DEPLOY_DIR / "nginx" / "templates" / "default.conf.template").read_text(encoding="utf-8")
    combined = "\n".join((nginx_conf, sec_headers, site_tpl))

    # 强制配置项
    for required in (
        "server_tokens off;",
        "client_max_body_size 25m;",
        "zone=auth_zone:10m rate=10r/m;",
        "zone=api_zone:10m rate=20r/s;",
        "zone=monitoring_zone:10m rate=2r/s;",
        "limit_req_status 429;",
        "Strict-Transport-Security",
        "X-Content-Type-Options",
        "X-Frame-Options",
        "Referrer-Policy",
        "Permissions-Policy",
        "Cross-Origin-Opener-Policy",
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline';",
        "frame-ancestors 'none'",
        r"location ~* \.map$",
        "location ^~ /_protected_files/",
        "internal;",
        "location = /api/v1/events/stream",
        "location ~ ^/api/v1/tenant/analysis/canvases/[^/]+/collab/ws$",
        "proxy_set_header Upgrade $http_upgrade;",
        'proxy_set_header Connection "upgrade";',
        "proxy_set_header X-Forwarded-Host $host;",
        "proxy_buffering off;",
        "proxy_read_timeout 3600s;",
        "X-Accel-Buffering",
        "location = /_monitoring/envelope",
        "return 405;",
        "RATE_LIMITED",
        "INTERNAL_ERROR",
        "/etc/nginx/runtime/maintenance.on",
        '"uri":"$logged_uri"',
        "map $uri $logged_uri {",
        '"~^[A-Za-z0-9._:-]{1,128}$"',
    ):
        assert required in combined, f"Nginx 配置缺失必选项：{required}"

    # X-Request-ID 映射：默认必须回退生成 $request_id，严禁 default $http_x_request_id 无条件透传脏请求头
    req_id_map = nginx_conf.split("map $http_x_request_id $req_id {", 1)[1].split("}", 1)[0]
    assert "default" in req_id_map
    assert "$request_id;" in req_id_map
    assert "default $http_x_request_id" not in req_id_map

    # Dockerfile 必须在构建期与运行期显式固化 UTF-8 编码环境变量（防 LC_ALL=C 解码异常）
    dockerfile_text = (REPO_ROOT / "backend" / "Dockerfile").read_text(encoding="utf-8")
    assert dockerfile_text.count("PYTHONUTF8=1") >= 2
    assert dockerfile_text.count("LANG=C.UTF-8") >= 2

    # 同源部署：禁止在生效配置中输出任何 Access-Control-Allow-* 跨域头（跳过注释行）
    active_lines = "\n".join(line for line in combined.splitlines() if not line.lstrip().startswith("#"))
    assert "Access-Control-Allow-" not in active_lines
    # 访问日志不得使用含查询串的 $request_uri，且必须使用经外链令牌脱敏后的 $logged_uri
    log_block = nginx_conf.split("log_format json_access", 1)[1].split(";", 1)[0]
    assert "$request_uri" not in log_block
    assert "$logged_uri" in log_block

    # 防止 Nginx error_page 继承覆盖陷阱：
    # 凡是局部声明 error_page 503 的 API location 必须显式保留 429/502/504 JSON 处理器
    for api_location_header in (
        "location = /api/v1/events/stream {",
        "location ~ ^/api/v1/tenant/analysis/canvases/[^/]+/collab/ws$ {",
        "location ~ ^/api/v1/session/(login|refresh|password|platform)$ {",
        "location ~ ^/api/v1/tenant/ai/conversations/[^/]+/chat$ {",
        "location /api/ {",
    ):
        assert api_location_header in site_tpl, f"缺少 API location：{api_location_header}"
        start_idx = site_tpl.index(api_location_header)
        end_idx = site_tpl.index("\n    }", start_idx)
        loc_block = site_tpl[start_idx:end_idx]
        assert "include /etc/nginx/security_headers.conf;" in loc_block, (
            f"{api_location_header} 必须包含 security_headers.conf"
        )
        for err_directive in (
            "error_page 429 = @rate_limited;",
            "error_page 502 = @upstream_502;",
            "error_page 504 = @upstream_504;",
            "error_page 503 = @maintenance_api;",
        ):
            assert err_directive in loc_block, (
                f"{api_location_header} 必须显式保留 {err_directive}，避免覆盖 server 级 JSON 错误映射"
            )
