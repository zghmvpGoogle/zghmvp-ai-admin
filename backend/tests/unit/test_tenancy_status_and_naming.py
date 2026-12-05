"""租户编码、库名、URL 安全边界、生产入口签名与展示状态判定纯函数单元测试。"""

import inspect
import traceback
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy.engine import make_url

from app.core.config_registry import (
    ConfigValueType,
    StricterDirection,
    get_config_declaration,
)
from app.core.config_store import get_config_value
from app.core.errors import ErrorCode
from app.core.secret_box import generate_encryption_key
from app.core.settings import Settings, SettingsError, load_settings
from app.db.platform.tenants import TenantLifecycleStatus
from app.tenancy import (
    DEFAULT_TENANT_POOL_MAX_OVERFLOW,
    DEFAULT_TENANT_POOL_SIZE,
    TENANT_POOL_MAX_OVERFLOW_KEY,
    TENANT_POOL_SIZE_KEY,
    TenantDisplayStatus,
    TenantUnavailableReason,
    build_tenant_database_url,
    decision_to_app_error,
    evaluate_tenant_access,
    open_tenant_provisioning_session,
    open_tenant_session,
    resolve_tenant_display_status,
    tenant_database_name,
    tenant_identity_marker,
    validate_tenant_code,
    validate_tenant_database_name,
    verify_platform_schema_head,
)

_HEAD = "ff414822ff18"
_OLD_REV = "000000000001"
_NOW = datetime(2026, 12, 4, 12, 0, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    "valid_code",
    [
        "ab",
        "alpha",
        "beta_01",
        "a" + "9" * 29,
        "z_0_a_1",
    ],
)
def test_validate_tenant_code_and_database_name_accept_valid_codes(valid_code: str) -> None:
    assert validate_tenant_code(valid_code) == valid_code
    db_name = tenant_database_name(valid_code)
    assert db_name == f"tenant_{valid_code}"
    assert validate_tenant_database_name(db_name) == db_name


@pytest.mark.parametrize(
    "bad_code",
    [
        "",
        "a",
        "a" * 31,
        "Alpha",
        "1alpha",
        "_alpha",
        "alpha-beta",
        "alpha beta",
        "alpha\n",
        "租户",
    ],
)
def test_validate_tenant_code_rejects_invalid_codes(bad_code: str) -> None:
    with pytest.raises(ValueError, match="租户编码格式无效"):
        validate_tenant_code(bad_code)
    with pytest.raises(ValueError, match="租户编码格式无效"):
        tenant_database_name(bad_code)


@pytest.mark.parametrize("bad_db", ["postgres", "platform", "tenant_", "tenant_a", "tenant_Bad", "other_alpha"])
def test_validate_tenant_database_name_rejects_invalid_names(bad_db: str) -> None:
    with pytest.raises(ValueError, match="格式无效"):
        validate_tenant_database_name(bad_db)


def test_tenant_identity_marker_format() -> None:
    tid = uuid4()
    assert tenant_identity_marker(tid) == f"zghmvp-tenant:{tid}"


def test_build_tenant_database_url_replaces_database_and_hides_password() -> None:
    secret = "super_secret_pw_9981"
    platform_url = f"postgresql+psycopg://admin:{secret}@db.internal:5432/platform_db"
    tenant_url = build_tenant_database_url(platform_url, "tenant_alpha")
    assert tenant_url.database == "tenant_alpha"
    assert tenant_url.username == "admin"
    assert tenant_url.password == secret
    assert secret not in str(tenant_url)
    assert secret not in repr(tenant_url)

    with pytest.raises(ValueError, match="postgresql\\+psycopg"):
        build_tenant_database_url("postgresql+psycopg2://u:p@localhost:5432/platform", "tenant_alpha")

    with pytest.raises(ValueError, match="dbname"):
        build_tenant_database_url(
            "postgresql+psycopg://u:p@localhost:5432/platform?dbname=other",
            "tenant_alpha",
        )

    with pytest.raises(ValueError, match="格式无效") as exc_info:
        build_tenant_database_url(f"postgresql+psycopg://u:{secret}@localhost:badport/platform", "tenant_alpha")
    assert secret not in str(exc_info.value)


@pytest.mark.parametrize(
    ("query_key", "expected_key"),
    [
        ("password", "password"),
        ("Password", "password"),
        ("sslpassword", "sslpassword"),
        ("SSLPassword", "sslpassword"),
    ],
)
def test_url_boundaries_reject_query_string_passwords_without_echoing_canary(
    query_key: str,
    expected_key: str,
) -> None:
    canary = "QUERY_SECRET_CANARY_88421"
    raw_url = f"postgresql+psycopg://admin@db.internal:5432/platform_db?{query_key}={canary}"

    # 1. build_tenant_database_url 拒绝字符串与 URL 对象形式的查询口令，且异常与堆栈均不含明文
    for candidate in (raw_url, make_url(raw_url)):
        err_text = ""
        tb_text = ""
        try:
            build_tenant_database_url(candidate, "tenant_alpha")
        except ValueError as exc:
            err_text = str(exc)
            tb_text = traceback.format_exc()
        assert expected_key in err_text
        assert canary not in err_text
        assert canary not in tb_text

    # 2. Settings.model_validate 与 load_settings 同样拒绝查询串口令且不回显明文
    val_err_text = ""
    val_tb_text = ""
    try:
        Settings.model_validate(
            {
                "platform_database_url": raw_url,
                "token_signing_key": "k" * 32,
                "app_env": "test",
                "file_storage_root": str(Path(__file__).resolve().parent),
            }
        )
    except ValidationError as exc:
        val_err_text = str(exc)
        val_tb_text = traceback.format_exc()
    assert expected_key in val_err_text
    assert canary not in val_err_text
    assert canary not in val_tb_text

    with pytest.raises(SettingsError, match=expected_key) as settings_exc:
        load_settings(
            env={
                "PLATFORM_DATABASE_URL": raw_url,
                "TOKEN_SIGNING_KEY": "k" * 32,
                "CONFIG_ENCRYPTION_KEY": generate_encryption_key(),
                "APP_ENV": "test",
                "FILE_STORAGE_ROOT": str(Path(__file__).resolve().parent),
                "FILE_DELIVERY_MODE": "direct",
            },
            env_file=None,
        )
    assert canary not in str(settings_exc.value)


def test_production_entrypoints_do_not_expose_override_bypass_parameters() -> None:
    open_params = set(inspect.signature(open_tenant_session).parameters)
    assert open_params.isdisjoint({"platform_database_url", "expected_schema_head"})
    assert "now" in open_params

    prov_params = set(inspect.signature(open_tenant_provisioning_session).parameters)
    assert "platform_database_url" not in prov_params

    verify_params = set(inspect.signature(verify_platform_schema_head).parameters)
    assert verify_params == {"platform_engine"}
    assert verify_params.isdisjoint({"expected_head", "alembic_ini"})


def test_tenancy_pool_config_declarations_registered_as_site_wide() -> None:
    size_decl = get_config_declaration(TENANT_POOL_SIZE_KEY)
    assert size_decl.value_type is ConfigValueType.INT
    assert size_decl.default == DEFAULT_TENANT_POOL_SIZE == 3
    assert size_decl.allow_tenant_override is False
    assert size_decl.stricter_direction is StricterDirection.NONE
    assert get_config_value(TENANT_POOL_SIZE_KEY) == 3

    overflow_decl = get_config_declaration(TENANT_POOL_MAX_OVERFLOW_KEY)
    assert overflow_decl.value_type is ConfigValueType.INT
    assert overflow_decl.default == DEFAULT_TENANT_POOL_MAX_OVERFLOW == 2
    assert overflow_decl.allow_tenant_override is False
    assert overflow_decl.stricter_direction is StricterDirection.NONE
    assert get_config_value(TENANT_POOL_MAX_OVERFLOW_KEY) == 2


def test_evaluate_tenant_access_covers_all_eight_matrix_cells() -> None:
    # 1. 不存在
    not_found = evaluate_tenant_access(exists=False, expected_schema_head=_HEAD, now=_NOW)
    assert not_found.allowed is False
    assert not_found.display_status is None
    assert not_found.error_code is ErrorCode.TENANT_UNAVAILABLE
    assert not_found.reason is TenantUnavailableReason.NOT_FOUND
    err_nf = decision_to_app_error(not_found)
    assert err_nf.status_code == 403
    assert err_nf.detail == {"reason": "not_found"}

    # 2. 开通中
    provisioning = evaluate_tenant_access(
        exists=True,
        lifecycle_status=TenantLifecycleStatus.PROVISIONING,
        schema_revision=None,
        expected_schema_head=_HEAD,
        expires_at=None,
        now=_NOW,
    )
    assert provisioning.allowed is False
    assert provisioning.display_status is TenantDisplayStatus.PROVISIONING
    assert provisioning.error_code is ErrorCode.TENANT_UNAVAILABLE
    assert provisioning.reason is TenantUnavailableReason.NOT_READY

    # 3. 开通失败
    failed = evaluate_tenant_access(
        exists=True,
        lifecycle_status=TenantLifecycleStatus.FAILED,
        schema_revision=None,
        expected_schema_head=_HEAD,
        expires_at=None,
        now=_NOW,
    )
    assert failed.allowed is False
    assert failed.display_status is TenantDisplayStatus.FAILED
    assert failed.error_code is ErrorCode.TENANT_UNAVAILABLE
    assert failed.reason is TenantUnavailableReason.NOT_READY

    # 4. 已停用
    disabled = evaluate_tenant_access(
        exists=True,
        lifecycle_status=TenantLifecycleStatus.DISABLED,
        schema_revision=_HEAD,
        expected_schema_head=_HEAD,
        expires_at=None,
        now=_NOW,
    )
    assert disabled.allowed is False
    assert disabled.display_status is TenantDisplayStatus.DISABLED
    assert disabled.error_code is ErrorCode.TENANT_UNAVAILABLE
    assert disabled.reason is TenantUnavailableReason.DISABLED

    # 5. 生命周期维护中
    maint_lifecycle = evaluate_tenant_access(
        exists=True,
        lifecycle_status=TenantLifecycleStatus.MAINTENANCE,
        schema_revision=_HEAD,
        expected_schema_head=_HEAD,
        expires_at=None,
        now=_NOW,
    )
    assert maint_lifecycle.allowed is False
    assert maint_lifecycle.display_status is TenantDisplayStatus.MAINTENANCE
    assert maint_lifecycle.error_code is ErrorCode.TENANT_MAINTENANCE
    assert maint_lifecycle.reason is None
    err_maint = decision_to_app_error(maint_lifecycle)
    assert err_maint.status_code == 503
    assert err_maint.detail is None

    # 6. 库版本不等于 head（即使生命周期为 ready）
    for bad_rev in (_OLD_REV, None):
        maint_rev = evaluate_tenant_access(
            exists=True,
            lifecycle_status=TenantLifecycleStatus.READY,
            schema_revision=bad_rev,
            expected_schema_head=_HEAD,
            expires_at=None,
            now=_NOW,
        )
        assert maint_rev.allowed is False
        assert maint_rev.display_status is TenantDisplayStatus.MAINTENANCE
        assert maint_rev.error_code is ErrorCode.TENANT_MAINTENANCE
        assert maint_rev.reason is None

    # 7. 已到期（过去时间与恰好等于当前时间均视为已到期）
    for expired_at in (_NOW - timedelta(seconds=1), _NOW):
        expired = evaluate_tenant_access(
            exists=True,
            lifecycle_status=TenantLifecycleStatus.READY,
            schema_revision=_HEAD,
            expected_schema_head=_HEAD,
            expires_at=expired_at,
            now=_NOW,
        )
        assert expired.allowed is False
        assert expired.display_status is TenantDisplayStatus.EXPIRED
        assert expired.error_code is ErrorCode.TENANT_UNAVAILABLE
        assert expired.reason is TenantUnavailableReason.EXPIRED

    # 8. 已就绪（无到期时间或到期时间在未来）
    for valid_expiry in (None, _NOW + timedelta(seconds=1)):
        ready = evaluate_tenant_access(
            exists=True,
            lifecycle_status=TenantLifecycleStatus.READY,
            schema_revision=_HEAD,
            expected_schema_head=_HEAD,
            expires_at=valid_expiry,
            now=_NOW,
        )
        assert ready.allowed is True
        assert ready.display_status is TenantDisplayStatus.READY
        assert ready.error_code is None
        assert ready.reason is None
        with pytest.raises(ValueError, match="放行判定"):
            decision_to_app_error(ready)


def test_display_status_priority_combinations_follow_decision_table() -> None:
    past = _NOW - timedelta(hours=1)

    # 优先级 1：provisioning / failed 高于维护（版本不符）与到期
    assert (
        resolve_tenant_display_status(
            lifecycle_status=TenantLifecycleStatus.PROVISIONING,
            schema_revision=_OLD_REV,
            expected_schema_head=_HEAD,
            expires_at=past,
            now=_NOW,
        )
        is TenantDisplayStatus.PROVISIONING
    )
    assert (
        resolve_tenant_display_status(
            lifecycle_status=TenantLifecycleStatus.FAILED,
            schema_revision=_OLD_REV,
            expected_schema_head=_HEAD,
            expires_at=past,
            now=_NOW,
        )
        is TenantDisplayStatus.FAILED
    )

    # 优先级 2：disabled 高于维护（版本不符）与到期
    assert (
        resolve_tenant_display_status(
            lifecycle_status=TenantLifecycleStatus.DISABLED,
            schema_revision=_OLD_REV,
            expected_schema_head=_HEAD,
            expires_at=past,
            now=_NOW,
        )
        is TenantDisplayStatus.DISABLED
    )

    # 优先级 3：维护中（生命周期或版本不符）高于已到期
    assert (
        resolve_tenant_display_status(
            lifecycle_status=TenantLifecycleStatus.MAINTENANCE,
            schema_revision=_HEAD,
            expected_schema_head=_HEAD,
            expires_at=past,
            now=_NOW,
        )
        is TenantDisplayStatus.MAINTENANCE
    )
    assert (
        resolve_tenant_display_status(
            lifecycle_status=TenantLifecycleStatus.READY,
            schema_revision=_OLD_REV,
            expected_schema_head=_HEAD,
            expires_at=past,
            now=_NOW,
        )
        is TenantDisplayStatus.MAINTENANCE
    )


@pytest.mark.parametrize("raw_status", ["disabled", "maintenance", "ready", "provisioning", "unknown", 123])
def test_status_functions_fail_closed_on_non_enum_lifecycle_status(raw_status: object) -> None:
    non_enum = cast(TenantLifecycleStatus, raw_status)
    with pytest.raises(TypeError, match="TenantLifecycleStatus"):
        resolve_tenant_display_status(
            lifecycle_status=non_enum,
            schema_revision=_HEAD,
            expected_schema_head=_HEAD,
            expires_at=None,
            now=_NOW,
        )
    with pytest.raises(TypeError, match="TenantLifecycleStatus"):
        evaluate_tenant_access(
            exists=True,
            lifecycle_status=non_enum,
            schema_revision=_HEAD,
            expected_schema_head=_HEAD,
            expires_at=None,
            now=_NOW,
        )


def test_status_functions_reject_naive_datetimes_fail_fast() -> None:
    naive = datetime(2026, 12, 4, 12, 0, 0)
    with pytest.raises(ValueError, match="时区"):
        resolve_tenant_display_status(
            lifecycle_status=TenantLifecycleStatus.READY,
            schema_revision=_HEAD,
            expected_schema_head=_HEAD,
            expires_at=naive,
            now=_NOW,
        )
    with pytest.raises(ValueError, match="时区"):
        resolve_tenant_display_status(
            lifecycle_status=TenantLifecycleStatus.READY,
            schema_revision=_HEAD,
            expected_schema_head=_HEAD,
            expires_at=None,
            now=naive,
        )
