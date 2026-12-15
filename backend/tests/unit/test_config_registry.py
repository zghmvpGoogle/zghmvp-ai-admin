import subprocess
import sys
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from app.auth.policy_cache import (
    get_grants_cache_max_entries,
    get_policy_calibration_interval_seconds,
)
from app.core.config_registry import (
    CONFIG_CALIBRATION_INTERVAL_SECONDS_KEY,
    DEFAULT_CONFIG_CALIBRATION_INTERVAL_SECONDS,
    DEFAULT_EXPORT_ASYNC_MAX_ROWS,
    DEFAULT_EXPORT_FILE_RETENTION_DAYS,
    DEFAULT_EXPORT_SYNC_MAX_ROWS,
    DEFAULT_GRANTS_CACHE_MAX_ENTRIES,
    DEFAULT_LOGIN_FAILURE_WINDOW_SECONDS,
    DEFAULT_LOGIN_LOCKOUT_SECONDS,
    DEFAULT_LOGIN_MAX_FAILURES,
    DEFAULT_OUTBOX_RELAY_BATCH_SIZE,
    DEFAULT_OUTBOX_RELAY_INTERVAL_SECONDS,
    DEFAULT_POLICY_CALIBRATION_INTERVAL_SECONDS,
    DEFAULT_TENANT_POOL_MAX_OVERFLOW,
    DEFAULT_TENANT_POOL_SIZE,
    DEFAULT_USERS_TRANSFER_REVOKE_OLD_ROLES,
    DEFAULT_WATERMARK_ENABLED,
    DEFAULT_WATERMARK_TEMPLATE,
    EXPORT_ASYNC_MAX_ROWS_KEY,
    EXPORT_FILE_RETENTION_DAYS_KEY,
    EXPORT_SYNC_MAX_ROWS_KEY,
    GRANTS_CACHE_MAX_ENTRIES_KEY,
    LOGIN_FAILURE_WINDOW_SECONDS_KEY,
    LOGIN_LOCKOUT_SECONDS_KEY,
    LOGIN_MAX_FAILURES_KEY,
    MAX_EXPORT_ASYNC_MAX_ROWS,
    MAX_EXPORT_FILE_RETENTION_DAYS,
    MAX_EXPORT_SYNC_MAX_ROWS,
    MAX_GRANTS_CACHE_MAX_ENTRIES,
    MAX_OUTBOX_RELAY_BATCH_SIZE,
    MAX_OUTBOX_RELAY_INTERVAL_SECONDS,
    MAX_POLICY_CALIBRATION_INTERVAL_SECONDS,
    MIN_EXPORT_ASYNC_MAX_ROWS,
    MIN_EXPORT_FILE_RETENTION_DAYS,
    MIN_EXPORT_SYNC_MAX_ROWS,
    MIN_GRANTS_CACHE_MAX_ENTRIES,
    MIN_OUTBOX_RELAY_BATCH_SIZE,
    MIN_OUTBOX_RELAY_INTERVAL_SECONDS,
    MIN_POLICY_CALIBRATION_INTERVAL_SECONDS,
    MONITORING_SERVER_DSN_KEY,
    OUTBOX_RELAY_BATCH_SIZE_KEY,
    OUTBOX_RELAY_INTERVAL_SECONDS_KEY,
    PAGE_SIZE_MAX_KEY,
    PASSWORD_MAX_LENGTH_KEY,
    PASSWORD_MIN_CHAR_CLASSES_KEY,
    PASSWORD_MIN_LENGTH_KEY,
    POLICY_CALIBRATION_INTERVAL_SECONDS_KEY,
    SESSION_ABSOLUTE_TIMEOUT_SECONDS_KEY,
    SESSION_ACCESS_TOKEN_TTL_SECONDS_KEY,
    SESSION_IDLE_TIMEOUT_SECONDS_KEY,
    TENANT_POOL_MAX_OVERFLOW_KEY,
    TENANT_POOL_SIZE_KEY,
    USERS_TRANSFER_REVOKE_OLD_ROLES_KEY,
    WATERMARK_ENABLED_KEY,
    WATERMARK_TEMPLATE_KEY,
    WORKER_CONCURRENCY_KEY,
    ConfigCategory,
    ConfigDeclaration,
    ConfigEffect,
    ConfigRegistry,
    ConfigRegistryError,
    ConfigValueType,
    StricterDirection,
    UnknownConfigError,
    get_config_declaration,
    list_config_categories,
    list_config_cross_rules,
    list_config_declarations,
    validate_watermark_template,
)
from app.core.config_store import get_config_value

BACKEND_DIR = Path(__file__).resolve().parents[2]


def test_complete_25_declarations_and_categories_and_cross_rules() -> None:
    declarations = list_config_declarations()
    assert len(declarations) >= 30
    assert len(list_config_categories()) >= 10
    assert len(list_config_cross_rules()) >= 5

    # 全站强制开启的两项密码不变量已移出配置声明（#94 工程决定 4）
    names = {item.name for item in declarations}
    assert "security.password_forbid_username" not in names
    assert "security.password_forbid_same_as_current" not in names


def test_page_size_max_is_registered_as_site_wide_limit() -> None:
    decl = get_config_declaration(PAGE_SIZE_MAX_KEY)
    assert decl.name == "pagination.page_size_max"
    assert decl.title == "列表每页上限"
    assert decl.category is ConfigCategory.PAGINATION
    assert decl.value_type is ConfigValueType.INT
    assert decl.default == 100
    assert (decl.minimum, decl.maximum) == (20, 500)
    assert decl.allow_tenant_override is False
    assert decl.stricter_direction is StricterDirection.NONE
    assert decl.effect is ConfigEffect.IMMEDIATE
    assert get_config_value(PAGE_SIZE_MAX_KEY) == 100


def test_password_and_login_configs_are_platform_only() -> None:
    expected = {
        PASSWORD_MIN_LENGTH_KEY: (10, 8, 64),
        PASSWORD_MAX_LENGTH_KEY: (128, 64, 256),
        PASSWORD_MIN_CHAR_CLASSES_KEY: (3, 2, 4),
        LOGIN_MAX_FAILURES_KEY: (DEFAULT_LOGIN_MAX_FAILURES, 3, 10),
        LOGIN_FAILURE_WINDOW_SECONDS_KEY: (DEFAULT_LOGIN_FAILURE_WINDOW_SECONDS, 300, 3600),
        LOGIN_LOCKOUT_SECONDS_KEY: (DEFAULT_LOGIN_LOCKOUT_SECONDS, 300, 86400),
    }
    for key, (default_val, min_val, max_val) in expected.items():
        decl = get_config_declaration(key)
        assert decl.category is ConfigCategory.SECURITY
        assert decl.value_type is ConfigValueType.INT
        assert decl.default == default_val
        assert (decl.minimum, decl.maximum) == (min_val, max_val)
        assert decl.allow_tenant_override is False
        assert decl.stricter_direction is StricterDirection.NONE
        assert get_config_value(key) == default_val


def test_session_and_export_and_display_and_monitoring_configs() -> None:
    for key, expected_default in (
        (SESSION_ACCESS_TOKEN_TTL_SECONDS_KEY, 900),
        (SESSION_IDLE_TIMEOUT_SECONDS_KEY, 28800),
        (SESSION_ABSOLUTE_TIMEOUT_SECONDS_KEY, 604800),
        (EXPORT_SYNC_MAX_ROWS_KEY, DEFAULT_EXPORT_SYNC_MAX_ROWS),
        (EXPORT_ASYNC_MAX_ROWS_KEY, DEFAULT_EXPORT_ASYNC_MAX_ROWS),
        (EXPORT_FILE_RETENTION_DAYS_KEY, DEFAULT_EXPORT_FILE_RETENTION_DAYS),
    ):
        decl = get_config_declaration(key)
        assert decl.value_type is ConfigValueType.INT
        assert decl.default == expected_default
        assert decl.allow_tenant_override is True
        assert decl.stricter_direction is StricterDirection.LOWER
        assert get_config_value(key) == expected_default

    assert (MIN_EXPORT_SYNC_MAX_ROWS, MAX_EXPORT_SYNC_MAX_ROWS) == (100, 5000)
    assert (MIN_EXPORT_ASYNC_MAX_ROWS, MAX_EXPORT_ASYNC_MAX_ROWS) == (5000, 200000)
    assert (MIN_EXPORT_FILE_RETENTION_DAYS, MAX_EXPORT_FILE_RETENTION_DAYS) == (1, 30)

    transfer_decl = get_config_declaration(USERS_TRANSFER_REVOKE_OLD_ROLES_KEY)
    assert transfer_decl.value_type is ConfigValueType.BOOL
    assert transfer_decl.default is DEFAULT_USERS_TRANSFER_REVOKE_OLD_ROLES is True
    assert transfer_decl.allow_tenant_override is True
    assert transfer_decl.stricter_direction is StricterDirection.NONE

    wm_enabled = get_config_declaration(WATERMARK_ENABLED_KEY)
    assert wm_enabled.value_type is ConfigValueType.BOOL
    assert wm_enabled.default is DEFAULT_WATERMARK_ENABLED is True
    assert wm_enabled.allow_tenant_override is True
    assert wm_enabled.stricter_direction is StricterDirection.HIGHER

    wm_tpl = get_config_declaration(WATERMARK_TEMPLATE_KEY)
    assert wm_tpl.value_type is ConfigValueType.STR
    assert wm_tpl.default == DEFAULT_WATERMARK_TEMPLATE == "{display_name} {username}"
    assert wm_tpl.allow_tenant_override is True
    assert wm_tpl.stricter_direction is StricterDirection.NONE

    dsn_decl = get_config_declaration(MONITORING_SERVER_DSN_KEY)
    assert dsn_decl.value_type is ConfigValueType.SECRET
    assert dsn_decl.default is None
    assert dsn_decl.allow_tenant_override is False
    assert get_config_value(MONITORING_SERVER_DSN_KEY) is None

    cal_decl = get_config_declaration(CONFIG_CALIBRATION_INTERVAL_SECONDS_KEY)
    assert cal_decl.default == DEFAULT_CONFIG_CALIBRATION_INTERVAL_SECONDS == 30
    assert (cal_decl.minimum, cal_decl.maximum) == (5, 300)


def test_tenancy_and_tasks_and_auth_configs_isolated_imports(monkeypatch: pytest.MonkeyPatch) -> None:
    assert (MIN_OUTBOX_RELAY_INTERVAL_SECONDS, MAX_OUTBOX_RELAY_INTERVAL_SECONDS) == (1, 60)
    assert (MIN_OUTBOX_RELAY_BATCH_SIZE, MAX_OUTBOX_RELAY_BATCH_SIZE) == (10, 1000)
    assert (MIN_GRANTS_CACHE_MAX_ENTRIES, MAX_GRANTS_CACHE_MAX_ENTRIES) == (100, 100000)
    assert (MIN_POLICY_CALIBRATION_INTERVAL_SECONDS, MAX_POLICY_CALIBRATION_INTERVAL_SECONDS) == (5, 300)

    assert get_config_declaration(TENANT_POOL_SIZE_KEY).effect is ConfigEffect.NEXT_POOL
    assert get_config_declaration(TENANT_POOL_MAX_OVERFLOW_KEY).effect is ConfigEffect.NEXT_POOL
    assert get_config_declaration(WORKER_CONCURRENCY_KEY).effect is ConfigEffect.WORKER_RESTART
    assert get_config_value(TENANT_POOL_SIZE_KEY) == DEFAULT_TENANT_POOL_SIZE == 3
    assert get_config_value(TENANT_POOL_MAX_OVERFLOW_KEY) == DEFAULT_TENANT_POOL_MAX_OVERFLOW == 2
    assert get_config_value(WORKER_CONCURRENCY_KEY) == 4
    assert get_config_value(OUTBOX_RELAY_INTERVAL_SECONDS_KEY) == DEFAULT_OUTBOX_RELAY_INTERVAL_SECONDS == 5
    assert get_config_value(OUTBOX_RELAY_BATCH_SIZE_KEY) == DEFAULT_OUTBOX_RELAY_BATCH_SIZE == 100
    assert get_config_value(GRANTS_CACHE_MAX_ENTRIES_KEY) == DEFAULT_GRANTS_CACHE_MAX_ENTRIES == 5000
    assert (
        get_config_value(POLICY_CALIBRATION_INTERVAL_SECONDS_KEY) == DEFAULT_POLICY_CALIBRATION_INTERVAL_SECONDS == 30
    )

    assert get_grants_cache_max_entries() == 5000
    assert get_policy_calibration_interval_seconds() == 30

    import app.auth.policy_cache as auth_policy_cache

    for valid_max in (100, 5000, 100000):
        monkeypatch.setattr(auth_policy_cache, "get_config_value", lambda _k, v=valid_max: v)
        assert get_grants_cache_max_entries() == valid_max
    for invalid_max in (99, 100001, 0, -1, True, False, "5000"):
        monkeypatch.setattr(auth_policy_cache, "get_config_value", lambda _k, v=invalid_max: v)
        with pytest.raises(ValueError, match="配置项 auth\\.grants_cache_max_entries 必须为 100–100000 之间的整数"):
            get_grants_cache_max_entries()

    for valid_interval in (5, 30, 300):
        monkeypatch.setattr(auth_policy_cache, "get_config_value", lambda _k, v=valid_interval: v)
        assert get_policy_calibration_interval_seconds() == valid_interval
    for invalid_interval in (4, 301, 0, -5, True, False, "30"):
        monkeypatch.setattr(auth_policy_cache, "get_config_value", lambda _k, v=invalid_interval: v)
        with pytest.raises(
            ValueError,
            match="配置项 auth\\.policy_calibration_interval_seconds 必须为 5–300 之间的整数",
        ):
            get_policy_calibration_interval_seconds()

    # 独立进程仅导入 config_registry，不触发业务或底座 I/O 模块导入
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys; "
                "from app.core.config_registry import get_config_declaration, "
                "TENANT_POOL_SIZE_KEY, OUTBOX_RELAY_INTERVAL_SECONDS_KEY, GRANTS_CACHE_MAX_ENTRIES_KEY; "
                "assert 'app.tenancy' not in sys.modules; "
                "assert 'app.tasks' not in sys.modules; "
                "assert 'app.auth' not in sys.modules; "
                "assert get_config_declaration(TENANT_POOL_SIZE_KEY).default == 3; "
                "assert get_config_declaration(OUTBOX_RELAY_INTERVAL_SECONDS_KEY).default == 5; "
                "assert get_config_declaration(GRANTS_CACHE_MAX_ENTRIES_KEY).default == 5000"
            ),
        ],
        cwd=BACKEND_DIR,
        capture_output=True,
        text=True,
        check=False,
    )
    assert probe.returncode == 0, probe.stderr


def test_watermark_template_validator() -> None:
    assert validate_watermark_template("{display_name} {username}") is None
    assert validate_watermark_template("{username}-{employee_no}@{tenant_name}") is None
    assert validate_watermark_template("{employee_no} {tenant_name}") is not None  # 缺 display_name / username
    assert validate_watermark_template("{display_name} {evil_var}") is not None  # 未允许占位符
    assert validate_watermark_template("{display_name} {unclosed") is not None  # 孤立花括号


def test_reading_unregistered_config_raises_fail_fast() -> None:
    with pytest.raises(UnknownConfigError, match="未登记的配置项"):
        get_config_declaration("nonexistent.setting")
    with pytest.raises(UnknownConfigError, match="未登记的配置项"):
        get_config_value("nonexistent.setting")


def test_registry_self_checks_enforce_declaration_invariants() -> None:
    assert set(ConfigValueType) == {
        ConfigValueType.INT,
        ConfigValueType.BOOL,
        ConfigValueType.STR,
        ConfigValueType.SECRET,
    }

    registry = ConfigRegistry()
    sample = ConfigDeclaration(
        name="session.sample_timeout",
        title="样例超时",
        description="样例超时说明",
        category=ConfigCategory.SESSION,
        value_type=ConfigValueType.INT,
        default=600,
        allow_tenant_override=True,
        stricter_direction=StricterDirection.LOWER,
        effect=ConfigEffect.IMMEDIATE,
        minimum=60,
        maximum=3600,
    )
    registered = registry.register(sample)

    with pytest.raises(ConfigRegistryError, match="已登记"):
        registry.register(sample)

    # 安全类允许租户覆盖但方向为 none -> 拒绝
    with pytest.raises(ConfigRegistryError, match="非 none 的单向收紧方向"):
        registry.register(
            ConfigDeclaration(
                name="security.bad_override",
                title="非法安全项",
                description="安全类不得允许无方向覆盖",
                category=ConfigCategory.SECURITY,
                value_type=ConfigValueType.INT,
                default=5,
                allow_tenant_override=True,
                stricter_direction=StricterDirection.NONE,
                effect=ConfigEffect.IMMEDIATE,
                minimum=1,
                maximum=10,
            )
        )

    # secret 默认值必须为 None
    with pytest.raises(ConfigRegistryError, match="默认值必须为 None"):
        registry.register(
            ConfigDeclaration(
                name="monitoring.bad_secret",
                title="非法敏感项",
                description="敏感项不得有默认值",
                category=ConfigCategory.MONITORING,
                value_type=ConfigValueType.SECRET,
                default="https://a@b/1",
                allow_tenant_override=False,
                stricter_direction=StricterDirection.NONE,
                effect=ConfigEffect.IMMEDIATE,
                minimum=12,
                maximum=256,
            )
        )

    # bool 不能当 int 默认值
    with pytest.raises(ConfigRegistryError, match="类型不匹配"):
        registry.register(
            ConfigDeclaration(
                name="system.bad_bool_as_int",
                title="非法布尔值",
                description="非法布尔值",
                category=ConfigCategory.SYSTEM,
                value_type=ConfigValueType.INT,
                default=True,
                allow_tenant_override=False,
                stricter_direction=StricterDirection.NONE,
                effect=ConfigEffect.IMMEDIATE,
                minimum=0,
                maximum=10,
            )
        )

    # 默认值越界 -> 拒绝
    with pytest.raises(ConfigRegistryError, match="不满足自身声明约束"):
        registry.register(
            ConfigDeclaration(
                name="system.out_of_bounds_default",
                title="越界默认值",
                description="越界默认值",
                category=ConfigCategory.SYSTEM,
                value_type=ConfigValueType.INT,
                default=999,
                allow_tenant_override=False,
                stricter_direction=StricterDirection.NONE,
                effect=ConfigEffect.IMMEDIATE,
                minimum=1,
                maximum=100,
            )
        )

    attr_name = "default"
    for exposed in (registered, registry.get_declaration("session.sample_timeout"), registry.list_declarations()[0]):
        with pytest.raises(FrozenInstanceError):
            setattr(exposed, attr_name, 999)


def test_analysis_model_tier_grants_declaration_and_validator() -> None:
    from uuid import uuid4

    from app.core.config_registry import (
        ANALYSIS_MODEL_TIER_GRANTS_KEY,
        DEFAULT_ANALYSIS_MODEL_TIER_GRANTS,
        validate_analysis_model_tier_grants,
    )
    from app.core.config_store import compute_effective_value, is_stricter_or_equal

    decl = get_config_declaration(ANALYSIS_MODEL_TIER_GRANTS_KEY)
    assert decl.allow_tenant_override is True
    assert decl.default == DEFAULT_ANALYSIS_MODEL_TIER_GRANTS == '{"*": "detail"}'
    assert decl.stricter_direction is StricterDirection.SUBSET
    assert decl.effect is ConfigEffect.IMMEDIATE

    mid = str(uuid4())
    assert validate_analysis_model_tier_grants("{}") is None
    assert validate_analysis_model_tier_grants('{"*": "summary"}') is None
    assert validate_analysis_model_tier_grants(f'{{"{mid}": "summary"}}') is None
    assert validate_analysis_model_tier_grants(f'{{"{mid}": "NONE"}}') is None
    assert validate_analysis_model_tier_grants("not-json") is not None
    assert validate_analysis_model_tier_grants("[]") is not None
    assert validate_analysis_model_tier_grants('{"not-a-uuid": "summary"}') is not None
    assert validate_analysis_model_tier_grants(f'{{"{mid}": "admin"}}') is not None

    # 租户必须按 UUID 逐项授权且不可超过平台上限，绝不允许租户写入通配符 *
    assert is_stricter_or_equal(
        StricterDirection.SUBSET,
        platform_value='{"*": "detail"}',
        override_value=f'{{"{mid}": "summary"}}',
    )
    assert not is_stricter_or_equal(
        StricterDirection.SUBSET,
        platform_value='{"*": "detail"}',
        override_value='{"*": "summary"}',
    )
    assert not is_stricter_or_equal(
        StricterDirection.SUBSET,
        platform_value='{"*": "schema"}',
        override_value=f'{{"{mid}": "summary"}}',
    )
    # 平台事后收紧上限时，已存在的租户逐模型授权自动被压紧至平台上限，不放开其他模型
    clamped, effective = compute_effective_value(
        decl,
        platform_value='{"*": "schema"}',
        override_value=f'{{"{mid}": "summary"}}',
    )
    assert effective is False
    assert clamped == f'{{"{mid}":"schema"}}'
