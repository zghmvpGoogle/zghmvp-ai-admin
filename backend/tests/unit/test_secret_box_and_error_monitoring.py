"""secret_box 主密钥加解密、config_store 纯规则与 error_monitoring 脱敏单元测试（#95 C2/C3/C4）。"""

from __future__ import annotations

import logging
from typing import Any, cast
from uuid import uuid4

import pytest
import sentry_sdk
from sentry_sdk.envelope import Envelope
from sentry_sdk.transport import Transport
from sentry_sdk.types import Event

from app.core.config_registry import (
    EXPORT_SYNC_MAX_ROWS_KEY,
    MONITORING_SERVER_DSN_KEY,
    WATERMARK_ENABLED_KEY,
    StricterDirection,
    get_config_declaration,
)
from app.core.config_store import (
    ConfigStore,
    ConfigStoreNotReady,
    bind_config_store,
    compute_allowed_range,
    compute_effective_value,
    get_config_value,
    is_locked_for_tenant,
    is_stricter_or_equal,
)
from app.core.error_monitoring import (
    bind_error_monitoring_to_config_store,
    configure_error_monitoring,
    scrub_sentry_event,
)
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import (
    CIPHERTEXT_FORMAT_VERSION,
    FINGERPRINT_BYTES,
    NONCE_BYTES,
    SecretBox,
    SecretBoxDecryptError,
    build_secret_aad,
    compute_key_fingerprint,
    decode_encryption_key,
    extract_secret_last4,
    generate_encryption_key,
)


class _MemorySentryTransport(Transport):
    """捕获发送给 Sentry 的全部脱敏后事件，供 C4 断言使用。"""

    def __init__(self, sink: list[dict[str, Any]]) -> None:
        super().__init__({})
        self._sink = sink

    def capture_envelope(self, envelope: Envelope) -> None:
        for item in envelope.items:
            if item.headers.get("type") == "event":
                payload = item.get_event()
                if isinstance(payload, dict):
                    self._sink.append(dict(payload))


def test_secret_box_format_aad_binding_and_key_rotation() -> None:
    key_a = generate_encryption_key()
    key_b = generate_encryption_key()
    box_a = SecretBox(key_a)
    box_b = SecretBox(key_b)

    plaintext = "https://secretkey99@sentry.example.com/42"
    aad_platform = build_secret_aad(scope="platform", key=MONITORING_SERVER_DSN_KEY)
    ct1 = box_a.encrypt(plaintext, aad=aad_platform)
    ct2 = box_a.encrypt(plaintext, aad=aad_platform)

    # 随机 nonce 保证相同明文密文不同，且头部格式符合 0x01 || 8B 指纹 || 12B nonce || GCM 密文+标签
    assert ct1 != ct2
    assert ct1[0] == CIPHERTEXT_FORMAT_VERSION
    assert ct1[1 : 1 + FINGERPRINT_BYTES] == compute_key_fingerprint(decode_encryption_key(key_a))
    assert len(ct1) >= 1 + FINGERPRINT_BYTES + NONCE_BYTES + 16
    assert plaintext.encode("utf-8") not in ct1
    assert box_a.decrypt(ct1, aad=aad_platform) == plaintext
    assert extract_secret_last4(plaintext) == "m/42"

    # AAD 绑定另一键或另一租户 -> 拒绝解密
    other_key_aad = build_secret_aad(scope="platform", key="other.secret")
    tenant_aad = build_secret_aad(scope="tenant", tenant_id=uuid4(), key=MONITORING_SERVER_DSN_KEY)
    with pytest.raises(SecretBoxDecryptError, match="认证校验失败"):
        box_a.decrypt(ct1, aad=other_key_aad)
    with pytest.raises(SecretBoxDecryptError, match="认证校验失败"):
        box_a.decrypt(ct1, aad=tenant_aad)

    # 换用另一主密钥 -> 指纹不匹配立即拒绝
    with pytest.raises(SecretBoxDecryptError, match="指纹不匹配"):
        box_b.decrypt(ct1, aad=aad_platform)


def test_unidirectional_stricter_and_effective_value_rules() -> None:
    export_decl = get_config_declaration(EXPORT_SYNC_MAX_ROWS_KEY)
    assert is_stricter_or_equal(StricterDirection.LOWER, platform_value=2000, override_value=1500) is True
    assert is_stricter_or_equal(StricterDirection.LOWER, platform_value=2000, override_value=2000) is True
    assert is_stricter_or_equal(StricterDirection.LOWER, platform_value=2000, override_value=2500) is False

    # 租户覆盖 1500，平台 2000 -> 生效 1500，override_effective=True
    assert compute_effective_value(export_decl, platform_value=2000, override_value=1500) == (1500, True)
    # 平台调严到 1000 后，旧覆盖 1500 自动失效 -> 生效 1000，override_effective=False
    assert compute_effective_value(export_decl, platform_value=1000, override_value=1500) == (1000, False)
    assert compute_allowed_range(export_decl, platform_value=1000) == (100, 1000)

    # 布尔项 HIGHER（只能开启）
    wm_decl = get_config_declaration(WATERMARK_ENABLED_KEY)
    assert is_stricter_or_equal(StricterDirection.HIGHER, platform_value=True, override_value=False) is False
    assert is_stricter_or_equal(StricterDirection.HIGHER, platform_value=False, override_value=True) is True
    assert compute_effective_value(wm_decl, platform_value=True, override_value=False) == (True, False)
    assert compute_effective_value(wm_decl, platform_value=False, override_value=True) == (True, True)
    assert is_locked_for_tenant(wm_decl, platform_value=True) is True
    assert is_locked_for_tenant(wm_decl, platform_value=False) is False


def test_unloaded_config_store_raises_fail_fast() -> None:
    empty_store = ConfigStore(platform_engine=None, secret_box=SecretBox(generate_encryption_key()))
    with bind_config_store(empty_store), pytest.raises(ConfigStoreNotReady, match="尚未加载"):
        get_config_value(EXPORT_SYNC_MAX_ROWS_KEY)


def test_c4_error_monitoring_scrubs_sensitive_data_and_reloads_on_dsn_change() -> None:
    captured: list[dict[str, Any]] = []
    dsn_1 = "https://publickey111@example.invalid/101"

    try:
        assert configure_error_monitoring(dsn_1, environment="test", transport=_MemorySentryTransport(captured)) is True

        # 直接验证 before_send 脱敏钩子清除认证头、Cookie、请求体、查询串令牌与栈帧局部变量
        raw_event: dict[str, Any] = {
            "request": {
                "url": "https://admin.example.com/api/v1/profile/me?access_token=tok_secret&page=1",
                "query_string": "access_token=tok_secret&refresh_token=rt_secret&page=1",
                "headers": {
                    "Authorization": "Bearer secret_jwt_token",
                    "Cookie": "refresh_token=super_secret_cookie",
                    "X-Request-Id": "req-123",
                },
                "data": {"password": "PlainPassword123!"},
                "cookies": {"refresh_token": "super_secret_cookie"},
            },
            "exception": {
                "values": [
                    {"stacktrace": {"frames": [{"filename": "app.py", "vars": {"secret_var": "leaked_local_val"}}]}}
                ]
            },
        }
        scrubbed = dict(scrub_sentry_event(cast(Event, raw_event), {}))
        req = cast(dict[str, Any], scrubbed["request"])
        req_headers = cast(dict[str, str], req["headers"])
        req_query = cast(str, req["query_string"])
        req_url = cast(str, req["url"])
        assert "Authorization" not in req_headers
        assert "Cookie" not in req_headers
        assert req_headers["X-Request-Id"] == "req-123"
        assert "data" not in req
        assert "cookies" not in req
        assert "tok_secret" not in req_query
        assert "rt_secret" not in req_query
        assert "tok_secret" not in req_url
        assert "page=1" in req_query
        exc_values = cast(list[dict[str, Any]], cast(dict[str, Any], scrubbed["exception"])["values"])
        frames = cast(list[dict[str, Any]], cast(dict[str, Any], exc_values[0]["stacktrace"])["frames"])
        assert "vars" not in frames[0]

        # 真实通过 sentry_sdk 捕获异常，验证发出事件不含局部变量与请求体（动态拼接值避免源码 context 干扰）
        try:
            local_secret = f"LOCAL_CANARY_{999 * 1001}"
            _ = local_secret
            raise RuntimeError("boom_for_c4_test")
        except RuntimeError as exc:
            sentry_sdk.capture_exception(exc)

        assert len(captured) == 1
        event_text = str(captured[0])
        assert "boom_for_c4_test" in event_text
        assert "LOCAL_CANARY_999999" not in event_text
        for exc_val in captured[0].get("exception", {}).get("values", []):
            for frame in exc_val.get("stacktrace", {}).get("frames", []):
                assert "vars" not in frame

        # 清除 DSN 后不再产生事件
        assert configure_error_monitoring(None) is False
        captured.clear()
        sentry_sdk.capture_message("should_not_be_sent")
        assert captured == []

        # 验证订阅 ConfigStore 后在 DSN 变化时无需重启即可重新初始化与关闭
        from datetime import UTC, datetime
        from types import MappingProxyType

        from app.core.config_store import PlatformConfigSnapshot, StoredSecretEntry

        dsn_2 = "https://publickey222@example.invalid/202"
        key = generate_encryption_key()
        box = SecretBox(key)
        store = ConfigStore(platform_engine=None, secret_box=box)
        store._platform_snapshot = PlatformConfigSnapshot(
            version=1,
            plain_values=MappingProxyType({}),
            secret_entries=MappingProxyType({}),
        )
        unsub = bind_error_monitoring_to_config_store(
            store,
            environment="test",
            transport=_MemorySentryTransport(captured),
        )
        try:
            assert not sentry_sdk.get_client().is_active()
            ct_dsn_2 = box.encrypt(dsn_2, aad=build_secret_aad(scope="platform", key=MONITORING_SERVER_DSN_KEY))
            store._platform_snapshot = PlatformConfigSnapshot(
                version=2,
                plain_values=MappingProxyType({}),
                secret_entries=MappingProxyType(
                    {
                        MONITORING_SERVER_DSN_KEY: StoredSecretEntry(
                            ciphertext=ct_dsn_2,
                            last4=extract_secret_last4(dsn_2),
                            updated_at=datetime.now(UTC),
                        )
                    }
                ),
            )
            store._notify_subscribers(frozenset({MONITORING_SERVER_DSN_KEY}))
            assert sentry_sdk.get_client().is_active()
            assert sentry_sdk.get_client().dsn == dsn_2
            # 清除后自动关闭
            store._platform_snapshot = PlatformConfigSnapshot(
                version=3,
                plain_values=MappingProxyType({}),
                secret_entries=MappingProxyType({}),
            )
            store._notify_subscribers(frozenset({MONITORING_SERVER_DSN_KEY}))
            assert not sentry_sdk.get_client().is_active()
        finally:
            unsub()
    finally:
        configure_error_monitoring(None)


def test_c2_secret_decrypt_failure_logs_only_key_and_scope(caplog: pytest.LogCaptureFixture) -> None:
    from datetime import UTC, datetime
    from types import MappingProxyType

    from app.core.config_store import PlatformConfigSnapshot, StoredSecretEntry

    secret_val = "https://canary_secret_98765@sentry.example.com/77"
    box_orig = SecretBox(generate_encryption_key())
    box_other = SecretBox(generate_encryption_key())
    ct = box_orig.encrypt(secret_val, aad=build_secret_aad(scope="platform", key=MONITORING_SERVER_DSN_KEY))

    store_wrong_key = ConfigStore(platform_engine=None, secret_box=box_other)
    store_wrong_key._platform_snapshot = PlatformConfigSnapshot(
        version=2,
        plain_values=MappingProxyType({}),
        secret_entries=MappingProxyType(
            {
                MONITORING_SERVER_DSN_KEY: StoredSecretEntry(
                    ciphertext=ct,
                    last4=extract_secret_last4(secret_val),
                    updated_at=datetime.now(UTC),
                )
            }
        ),
    )

    caplog.set_level(logging.ERROR, logger="app.core.config_store")
    with pytest.raises(AppError) as exc_info:
        store_wrong_key.get_value(MONITORING_SERVER_DSN_KEY)
    assert exc_info.value.code is ErrorCode.INTERNAL_ERROR
    assert secret_val not in str(exc_info.value)

    records = [rec for rec in caplog.records if rec.name == "app.core.config_store"]
    assert records
    assert getattr(records[-1], "config_key", None) == MONITORING_SERVER_DSN_KEY
    assert getattr(records[-1], "config_scope", None) == "platform"
    assert secret_val not in caplog.text
