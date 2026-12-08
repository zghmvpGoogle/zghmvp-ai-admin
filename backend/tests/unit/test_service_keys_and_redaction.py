"""服务账号 API 密钥原语、CIDR 校验与日志脱敏单元测试。"""

from uuid import uuid4

import pytest

from app.auth.service_keys import (
    generate_service_account_key,
    hash_service_account_key,
    is_client_ip_allowed,
    is_service_account_forbidden_permission,
    normalize_allowed_cidrs,
    normalize_client_ip,
    parse_service_account_key,
    verify_service_account_key_hash,
)
from app.core.redaction import REDACTED_VALUE, redact_mapping, redact_text


def test_generate_parse_and_verify_service_account_key() -> None:
    raw_key, key_prefix, key_hash = generate_service_account_key("alpha_01")
    assert raw_key.startswith("zghk_alpha_01.")
    assert key_prefix.startswith("zghk_alpha_01.")
    assert key_prefix.endswith("...")
    assert len(key_prefix) < len(raw_key)
    assert len(key_hash) == 64
    assert key_hash == hash_service_account_key(raw_key)

    parsed = parse_service_account_key(raw_key)
    assert parsed == ("alpha_01", key_hash)
    assert verify_service_account_key_hash(parsed[1], key_hash) is True
    assert verify_service_account_key_hash(hash_service_account_key(raw_key + "x"), key_hash) is False

    # 非法格式均返回 None
    assert parse_service_account_key("not_a_key") is None
    assert parse_service_account_key("zghk_alpha_01") is None
    assert parse_service_account_key("zghk_BADCODE." + "a" * 43) is None
    assert parse_service_account_key("zghk_alpha_01.short") is None
    assert parse_service_account_key("zghk_alpha_01.a.b") is None


def test_normalize_cidrs_and_ip_matching() -> None:
    cidrs = normalize_allowed_cidrs([" 10.0.1.55/24 ", "192.168.1.10", "2001:db8::5/64", "10.0.1.99/24"])
    assert cidrs == ["10.0.1.0/24", "192.168.1.10/32", "2001:db8::/64"]

    # 空列表表示不限制来源 IP
    assert is_client_ip_allowed("8.8.8.8", []) is True
    assert is_client_ip_allowed(None, []) is True

    # IPv4 / IPv6 与 IPv4-mapped IPv6 匹配
    assert is_client_ip_allowed("10.0.1.200", cidrs) is True
    assert is_client_ip_allowed("::ffff:10.0.1.200", cidrs) is True
    assert is_client_ip_allowed("192.168.1.10", cidrs) is True
    assert is_client_ip_allowed("192.168.1.11", cidrs) is False
    assert is_client_ip_allowed("2001:db8::1234", cidrs) is True
    assert is_client_ip_allowed("2001:db9::1", cidrs) is False
    assert is_client_ip_allowed("not-an-ip", cidrs) is False
    assert is_client_ip_allowed(None, cidrs) is False

    assert normalize_client_ip("::ffff:127.0.0.1") == "127.0.0.1"
    assert normalize_client_ip("invalid") is None

    with pytest.raises(ValueError, match="来源 IP 网段格式无效"):
        normalize_allowed_cidrs(["999.999.0.1/24"])


def test_service_account_forbidden_permissions() -> None:
    assert is_service_account_forbidden_permission("system:service_account:read") is True
    assert is_service_account_forbidden_permission("system:service_account:key_manage") is True
    assert is_service_account_forbidden_permission("approval:request:read") is True
    assert is_service_account_forbidden_permission("user:employee:read") is False
    assert is_service_account_forbidden_permission("org:department:read") is False


def test_log_redaction_strips_zghk_keys_and_preserves_uuids() -> None:
    raw_key, _prefix, _hash = generate_service_account_key("tenant_alpha")
    sample_uuid = str(uuid4())
    message = f"请求 {sample_uuid} 使用密钥 {raw_key} 访问失败，头 Authorization: Bearer {raw_key}"
    redacted = redact_text(message)
    assert raw_key not in redacted
    assert "zghk_" not in redacted
    assert sample_uuid in redacted
    assert "[凭据]" in redacted

    payload = {
        "raw_key": raw_key,
        "key_hash": _hash,
        "note": f"泄漏文本 {raw_key} 与 {sample_uuid}",
    }
    cleaned = redact_mapping(payload)
    assert cleaned["raw_key"] == REDACTED_VALUE
    assert cleaned["key_hash"] == REDACTED_VALUE
    assert isinstance(cleaned["note"], str)
    assert raw_key not in cleaned["note"]
    assert sample_uuid in cleaned["note"]
