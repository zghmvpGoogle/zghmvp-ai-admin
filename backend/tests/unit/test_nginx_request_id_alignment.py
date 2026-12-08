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
