"""服务账号权限硬禁区前缀规则固定测试（ADR 0015）。

前缀清单与其在当前权限目录上的命中结果均为签定内容，增删须另写 ADR，不得为通过测试而改期望值。
"""

import re
from pathlib import Path

import pytest

from app.auth.permissions import (
    ASSESSMENT_DASHBOARD_READ,
    ASSESSMENT_RESULT_READ,
    ASSESSMENT_SCHEME_READ,
    list_permission_codes,
)
from app.auth.service_keys import (
    SERVICE_ACCOUNT_FORBIDDEN_PERMISSION_PREFIXES,
    is_service_account_forbidden_permission,
)

# ADR 0015 签定的服务账号禁止前缀（顺序无关）
_SIGNED_FORBIDDEN_PREFIXES = frozenset(
    {
        "system:service_account:",
        "approval:request:",
        "auth:access_review:",
        "analysis:",
        "assessment:data_source:",
        "assessment:scheme:manage",
        "assessment:formula:",
        "assessment:run:",
        "assessment:result:export",
    }
)

# 当前权限目录中落入禁区的全部权限码
_EXPECTED_FORBIDDEN_CODES = frozenset(
    {
        "approval:request:read",
        "analysis:dataset:read",
        "analysis:python:author",
        "analysis:canvas:execute",
        "analysis:canvas:manage",
        "analysis:canvas:read",
        "analysis:dataset:manage",
        "assessment:data_source:manage",
        "assessment:data_source:read",
        "assessment:formula:edit",
        "assessment:formula:publish_request",
        "assessment:result:export",
        "assessment:run:execute",
        "assessment:scheme:manage",
        "auth:access_review:decide",
        "auth:access_review:manage",
        "auth:access_review:read",
        "system:service_account:create",
        "system:service_account:key_manage",
        "system:service_account:read",
        "system:service_account:update",
    }
)


def test_forbidden_prefixes_match_signed_adr() -> None:
    adr = Path(__file__).resolve().parents[3] / "docs/adr/0015-service-account-forbidden-permission-prefixes.md"
    documented = re.findall(r"^\|\s*`([^`]+)`\s*\|", adr.read_text(encoding="utf-8"), re.MULTILINE)
    assert sorted(documented) == sorted(_SIGNED_FORBIDDEN_PREFIXES)
    assert len(SERVICE_ACCOUNT_FORBIDDEN_PERMISSION_PREFIXES) == len(_SIGNED_FORBIDDEN_PREFIXES)
    assert frozenset(SERVICE_ACCOUNT_FORBIDDEN_PERMISSION_PREFIXES) == _SIGNED_FORBIDDEN_PREFIXES


def test_forbidden_codes_in_catalog_are_pinned() -> None:
    forbidden = frozenset(code for code in list_permission_codes() if is_service_account_forbidden_permission(code))
    assert forbidden == _EXPECTED_FORBIDDEN_CODES


@pytest.mark.parametrize("prefix", sorted(_SIGNED_FORBIDDEN_PREFIXES))
def test_every_prefix_covers_a_registered_permission(prefix: str) -> None:
    assert any(code.startswith(prefix) for code in list_permission_codes()), (
        f"禁止前缀 {prefix!r} 未命中任何已登记权限码"
    )


@pytest.mark.parametrize("code", [ASSESSMENT_SCHEME_READ, ASSESSMENT_RESULT_READ, ASSESSMENT_DASHBOARD_READ])
def test_adjacent_read_only_assessment_permissions_stay_grantable(code: str) -> None:
    assert is_service_account_forbidden_permission(code) is False


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        # 以 ":" 结尾的条目封住整个命名空间，后续新增的同命名空间权限码自动落入禁区
        ("assessment:run:future_action", True),
        ("system:service_account:future_action", True),
        # 前后空白不影响判定
        ("  assessment:result:export  ", True),
        # 仅前缀相似、不在命名空间内的权限码不受影响
        ("assessment:runner:read", False),
        ("approval:requests:read", False),
    ],
)
def test_prefix_matching_semantics(code: str, expected: bool) -> None:
    assert is_service_account_forbidden_permission(code) is expected
