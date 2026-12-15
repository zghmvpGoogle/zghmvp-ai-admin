"""Nginx 的 X-Request-ID 白名单正则与后端 resolve_request_id 逐例一致：合法值透传，非法值重新生成。"""

import re
from pathlib import Path

import pytest

from app.core.request_id import resolve_request_id

REPO_ROOT = Path(__file__).resolve().parents[3]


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
