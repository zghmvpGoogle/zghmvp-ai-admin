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
    CONFIG_REGISTRY,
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
    OUTBOX_RELAY_BATCH_SIZE_KEY,
    OUTBOX_RELAY_INTERVAL_SECONDS_KEY,
    PAGE_SIZE_MAX_KEY,
    PASSWORD_FORBID_SAME_AS_CURRENT_KEY,
    PASSWORD_FORBID_USERNAME_KEY,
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
    WORKER_CONCURRENCY_KEY,
    ConfigDeclaration,
    ConfigRegistry,
    ConfigRegistryError,
    ConfigValueType,
    StricterDirection,
    UnknownConfigError,
    get_config_declaration,
    get_config_value,
    list_config_declarations,
)

BACKEND_DIR = Path(__file__).resolve().parents[2]


def test_page_size_max_is_registered_as_site_wide_limit() -> None:
    decl = get_config_declaration(PAGE_SIZE_MAX_KEY)
    assert decl.name == "pagination.page_size_max"
    assert decl.description
    assert decl.value_type is ConfigValueType.INT
    assert decl.default == 100
    assert decl.allow_tenant_override is False
    assert decl.sensitive is False
    assert decl.stricter_direction is StricterDirection.NONE
    assert get_config_value(PAGE_SIZE_MAX_KEY) == 100
    assert decl in list_config_declarations()
    assert CONFIG_REGISTRY.get_value(PAGE_SIZE_MAX_KEY) == 100


def test_password_policy_configs_are_registered_with_q7_defaults_and_stricter_directions() -> None:
    expected = {
        PASSWORD_MIN_LENGTH_KEY: (ConfigValueType.INT, 10, True, False, StricterDirection.HIGHER),
        PASSWORD_MAX_LENGTH_KEY: (ConfigValueType.INT, 128, False, False, StricterDirection.NONE),
        PASSWORD_MIN_CHAR_CLASSES_KEY: (ConfigValueType.INT, 3, True, False, StricterDirection.HIGHER),
        PASSWORD_FORBID_USERNAME_KEY: (ConfigValueType.BOOL, True, False, False, StricterDirection.NONE),
        PASSWORD_FORBID_SAME_AS_CURRENT_KEY: (ConfigValueType.BOOL, True, False, False, StricterDirection.NONE),
    }
    registered_names = {item.name for item in list_config_declarations()}
    for key, (val_type, default, allow_override, sensitive, direction) in expected.items():
        decl = get_config_declaration(key)
        assert decl.description
        assert decl.value_type is val_type
        assert decl.default == default
        assert decl.allow_tenant_override is allow_override
        assert decl.sensitive is sensitive
        assert decl.stricter_direction is direction
        assert get_config_value(key) == default
        assert key in registered_names


def test_login_lockout_configs_are_registered_with_q7_defaults_and_stricter_directions() -> None:
    expected = {
        LOGIN_MAX_FAILURES_KEY: (
            "security.login_max_failures",
            DEFAULT_LOGIN_MAX_FAILURES,
            5,
            StricterDirection.LOWER,
        ),
        LOGIN_FAILURE_WINDOW_SECONDS_KEY: (
            "security.login_failure_window_seconds",
            DEFAULT_LOGIN_FAILURE_WINDOW_SECONDS,
            900,
            StricterDirection.HIGHER,
        ),
        LOGIN_LOCKOUT_SECONDS_KEY: (
            "security.login_lockout_seconds",
            DEFAULT_LOGIN_LOCKOUT_SECONDS,
            900,
            StricterDirection.HIGHER,
        ),
    }
    registered_names = {item.name for item in list_config_declarations()}
    for key, (expected_name, default_const, expected_val, expected_direction) in expected.items():
        assert key == expected_name
        decl = get_config_declaration(key)
        assert decl.description
        assert decl.value_type is ConfigValueType.INT
        assert decl.default == default_const == expected_val
        assert decl.allow_tenant_override is True
        assert decl.sensitive is False
        assert decl.stricter_direction is expected_direction
        assert get_config_value(key) == expected_val
        assert key in registered_names


def test_session_timeout_configs_are_registered_with_q7_defaults_and_lower_stricter_direction() -> None:
    expected = {
        SESSION_ACCESS_TOKEN_TTL_SECONDS_KEY: ("session.access_token_ttl_seconds", 900),
        SESSION_IDLE_TIMEOUT_SECONDS_KEY: ("session.idle_timeout_seconds", 28800),
        SESSION_ABSOLUTE_TIMEOUT_SECONDS_KEY: ("session.absolute_timeout_seconds", 604800),
    }
    registered_names = {item.name for item in list_config_declarations()}
    for key, (expected_name, expected_default) in expected.items():
        assert key == expected_name
        decl = get_config_declaration(key)
        assert decl.description
        assert decl.value_type is ConfigValueType.INT
        assert decl.default == expected_default
        assert decl.allow_tenant_override is True
        assert decl.sensitive is False
        assert decl.stricter_direction is StricterDirection.LOWER
        assert get_config_value(key) == expected_default
        assert key in registered_names


def test_tenancy_pool_configs_registered_directly_without_importing_tenancy() -> None:
    expected = {
        TENANT_POOL_SIZE_KEY: (ConfigValueType.INT, DEFAULT_TENANT_POOL_SIZE, 3),
        TENANT_POOL_MAX_OVERFLOW_KEY: (ConfigValueType.INT, DEFAULT_TENANT_POOL_MAX_OVERFLOW, 2),
    }
    registered_names = {item.name for item in list_config_declarations()}
    for key, (val_type, default_const, expected_val) in expected.items():
        decl = get_config_declaration(key)
        assert decl.description
        assert decl.value_type is val_type
        assert decl.default == default_const == expected_val
        assert decl.allow_tenant_override is False
        assert decl.sensitive is False
        assert decl.stricter_direction is StricterDirection.NONE
        assert get_config_value(key) == expected_val
        assert key in registered_names

    # 在全新进程中仅导入 config_registry（不导入 app.tenancy），即可直接读取这两项配置声明
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys; "
                "from app.core.config_registry import get_config_value, "
                "TENANT_POOL_SIZE_KEY, TENANT_POOL_MAX_OVERFLOW_KEY; "
                "assert 'app.tenancy' not in sys.modules; "
                "assert get_config_value(TENANT_POOL_SIZE_KEY) == 3; "
                "assert get_config_value(TENANT_POOL_MAX_OVERFLOW_KEY) == 2"
            ),
        ],
        cwd=BACKEND_DIR,
        capture_output=True,
        text=True,
        check=False,
    )
    assert probe.returncode == 0, probe.stderr


def test_worker_concurrency_is_registered_as_site_wide_default() -> None:
    decl = get_config_declaration(WORKER_CONCURRENCY_KEY)
    assert decl.name == "tasks.worker_concurrency"
    assert decl.description
    assert decl.value_type is ConfigValueType.INT
    assert decl.default == 4
    assert decl.allow_tenant_override is False
    assert decl.sensitive is False
    assert decl.stricter_direction is StricterDirection.NONE
    assert get_config_value(WORKER_CONCURRENCY_KEY) == 4
    assert decl in list_config_declarations()


def test_outbox_relay_configs_registered_directly_without_importing_tasks() -> None:
    assert (MIN_OUTBOX_RELAY_INTERVAL_SECONDS, MAX_OUTBOX_RELAY_INTERVAL_SECONDS) == (1, 60)
    assert (MIN_OUTBOX_RELAY_BATCH_SIZE, MAX_OUTBOX_RELAY_BATCH_SIZE) == (10, 1000)

    expected = {
        OUTBOX_RELAY_INTERVAL_SECONDS_KEY: (
            "tasks.outbox_relay_interval_seconds",
            DEFAULT_OUTBOX_RELAY_INTERVAL_SECONDS,
            5,
        ),
        OUTBOX_RELAY_BATCH_SIZE_KEY: (
            "tasks.outbox_relay_batch_size",
            DEFAULT_OUTBOX_RELAY_BATCH_SIZE,
            100,
        ),
    }
    registered_names = {item.name for item in list_config_declarations()}
    for key, (expected_name, default_const, expected_val) in expected.items():
        assert key == expected_name
        decl = get_config_declaration(key)
        assert decl.description
        assert decl.value_type is ConfigValueType.INT
        assert decl.default == default_const == expected_val
        assert decl.allow_tenant_override is False
        assert decl.sensitive is False
        assert decl.stricter_direction is StricterDirection.NONE
        assert get_config_value(key) == expected_val
        assert key in registered_names

    # 全新进程仅导入 config_registry（不导入 app.tasks），即可直接读取两项发件箱转交配置声明
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys; "
                "from app.core.config_registry import get_config_value, "
                "OUTBOX_RELAY_INTERVAL_SECONDS_KEY, OUTBOX_RELAY_BATCH_SIZE_KEY; "
                "assert 'app.tasks' not in sys.modules; "
                "assert get_config_value(OUTBOX_RELAY_INTERVAL_SECONDS_KEY) == 5; "
                "assert get_config_value(OUTBOX_RELAY_BATCH_SIZE_KEY) == 100"
            ),
        ],
        cwd=BACKEND_DIR,
        capture_output=True,
        text=True,
        check=False,
    )
    assert probe.returncode == 0, probe.stderr


def test_auth_policy_cache_and_calibration_configs_and_range_getters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert (MIN_GRANTS_CACHE_MAX_ENTRIES, MAX_GRANTS_CACHE_MAX_ENTRIES) == (100, 100000)
    assert (MIN_POLICY_CALIBRATION_INTERVAL_SECONDS, MAX_POLICY_CALIBRATION_INTERVAL_SECONDS) == (5, 300)

    expected = {
        GRANTS_CACHE_MAX_ENTRIES_KEY: (
            "auth.grants_cache_max_entries",
            DEFAULT_GRANTS_CACHE_MAX_ENTRIES,
            5000,
            (
                "有效授权进程内缓存条目上限（按租户、员工与策略版本计，超出按最近最少使用淘汰；"
                "允许范围 100–100000，平台级，不允许租户覆盖）"
            ),
        ),
        POLICY_CALIBRATION_INTERVAL_SECONDS_KEY: (
            "auth.policy_calibration_interval_seconds",
            DEFAULT_POLICY_CALIBRATION_INTERVAL_SECONDS,
            30,
            (
                "授权策略版本周期校准间隔（秒，兜住租户库已提交但变更通知未发出的情况；"
                "允许范围 5–300，平台级，不允许租户覆盖）"
            ),
        ),
    }
    registered_names = {item.name for item in list_config_declarations()}
    for key, (expected_name, default_const, expected_val, expected_desc) in expected.items():
        assert key == expected_name
        decl = get_config_declaration(key)
        assert decl.description == expected_desc
        assert decl.value_type is ConfigValueType.INT
        assert decl.default == default_const == expected_val
        assert decl.allow_tenant_override is False
        assert decl.sensitive is False
        assert decl.stricter_direction is StricterDirection.NONE
        assert get_config_value(key) == expected_val
        assert key in registered_names

    assert get_grants_cache_max_entries() == 5000
    assert get_policy_calibration_interval_seconds() == 30

    # 边界合法值放行，越界、布尔值与字符串直接抛出 ValueError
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

    # 全新进程仅导入 config_registry（不导入 app.auth），即可直接读取两项授权缓存配置声明
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys; "
                "from app.core.config_registry import get_config_value, "
                "GRANTS_CACHE_MAX_ENTRIES_KEY, POLICY_CALIBRATION_INTERVAL_SECONDS_KEY; "
                "assert 'app.auth' not in sys.modules; "
                "assert get_config_value(GRANTS_CACHE_MAX_ENTRIES_KEY) == 5000; "
                "assert get_config_value(POLICY_CALIBRATION_INTERVAL_SECONDS_KEY) == 30"
            ),
        ],
        cwd=BACKEND_DIR,
        capture_output=True,
        text=True,
        check=False,
    )
    assert probe.returncode == 0, probe.stderr


def test_users_transfer_revoke_old_roles_config_is_registered_with_tenant_override() -> None:
    assert USERS_TRANSFER_REVOKE_OLD_ROLES_KEY == "users.transfer_revoke_old_roles"
    assert DEFAULT_USERS_TRANSFER_REVOKE_OLD_ROLES is True
    decl = get_config_declaration(USERS_TRANSFER_REVOKE_OLD_ROLES_KEY)
    assert decl.name == "users.transfer_revoke_old_roles"
    assert decl.description == "员工调岗时是否默认回收原主部门域上的角色分配"
    assert decl.value_type is ConfigValueType.BOOL
    assert decl.default is True
    assert decl.allow_tenant_override is True
    assert decl.sensitive is False
    assert decl.stricter_direction is StricterDirection.NONE
    assert get_config_value(USERS_TRANSFER_REVOKE_OLD_ROLES_KEY) is True
    assert decl in list_config_declarations()


def test_export_configs_are_registered_with_defaults_ranges_and_lower_stricter_direction() -> None:
    assert (MIN_EXPORT_SYNC_MAX_ROWS, MAX_EXPORT_SYNC_MAX_ROWS) == (100, 5000)
    assert (MIN_EXPORT_ASYNC_MAX_ROWS, MAX_EXPORT_ASYNC_MAX_ROWS) == (5000, 200000)
    assert (MIN_EXPORT_FILE_RETENTION_DAYS, MAX_EXPORT_FILE_RETENTION_DAYS) == (1, 30)

    expected = {
        EXPORT_SYNC_MAX_ROWS_KEY: ("export.sync_max_rows", DEFAULT_EXPORT_SYNC_MAX_ROWS, 2000),
        EXPORT_ASYNC_MAX_ROWS_KEY: ("export.async_max_rows", DEFAULT_EXPORT_ASYNC_MAX_ROWS, 100000),
        EXPORT_FILE_RETENTION_DAYS_KEY: ("export.file_retention_days", DEFAULT_EXPORT_FILE_RETENTION_DAYS, 7),
    }
    registered_names = {item.name for item in list_config_declarations()}
    for key, (expected_name, default_const, expected_val) in expected.items():
        assert key == expected_name
        decl = get_config_declaration(key)
        assert decl.description
        assert decl.value_type is ConfigValueType.INT
        assert decl.default == default_const == expected_val
        assert decl.allow_tenant_override is True
        assert decl.sensitive is False
        assert decl.stricter_direction is StricterDirection.LOWER
        assert get_config_value(key) == expected_val
        assert key in registered_names


def test_reading_unregistered_config_raises_fail_fast() -> None:
    with pytest.raises(UnknownConfigError, match="未登记的配置项"):
        get_config_declaration("nonexistent.setting")
    with pytest.raises(UnknownConfigError, match="未登记的配置项"):
        get_config_value("nonexistent.setting")


def test_registry_allows_only_immutable_scalars_and_rejects_invalid_entries() -> None:
    assert set(ConfigValueType) == {ConfigValueType.INT, ConfigValueType.BOOL, ConfigValueType.STR}

    registry = ConfigRegistry()
    sample = ConfigDeclaration(
        name="security.max_attempts",
        description="连续登录失败锁定阈值",
        value_type=ConfigValueType.INT,
        default=5,
        allow_tenant_override=True,
        sensitive=False,
        stricter_direction=StricterDirection.LOWER,
    )
    registered = registry.register(sample)

    with pytest.raises(ConfigRegistryError, match="已登记"):
        registry.register(sample)

    # bool 是 int 的子类，登记表必须拒绝把 bool 当成 INT 默认值
    with pytest.raises(ConfigRegistryError, match="类型不匹配"):
        registry.register(
            ConfigDeclaration(
                name="bad.bool_as_int",
                description="非法布尔值",
                value_type=ConfigValueType.INT,
                default=True,
                allow_tenant_override=False,
                sensitive=False,
                stricter_direction=StricterDirection.NONE,
            )
        )

    # 已登记对象为 frozen dataclass 且默认值仅不可变标量，任何外部访问入口均不可改写默认值
    attr_name = "default"
    for exposed in (registered, registry.get_declaration("security.max_attempts"), registry.list_declarations()[0]):
        with pytest.raises(FrozenInstanceError):
            setattr(exposed, attr_name, 999)
    assert registry.get_value("security.max_attempts") == 5
