import pytest

from app.core.config_registry import (
    CONFIG_REGISTRY,
    PAGE_SIZE_MAX_KEY,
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


def test_page_size_max_is_registered_with_full_metadata() -> None:
    decl = get_config_declaration(PAGE_SIZE_MAX_KEY)
    assert decl.name == "pagination.page_size_max"
    assert decl.description
    assert decl.value_type is ConfigValueType.INT
    assert decl.default == 100
    assert decl.allow_tenant_override is True
    assert decl.sensitive is False
    assert decl.stricter_direction is StricterDirection.LOWER
    assert get_config_value(PAGE_SIZE_MAX_KEY) == 100
    assert list_config_declarations() == (decl,)


def test_reading_unregistered_config_raises_fail_fast() -> None:
    with pytest.raises(UnknownConfigError, match="未登记的配置项"):
        get_config_declaration("nonexistent.setting")
    with pytest.raises(UnknownConfigError, match="未登记的配置项"):
        get_config_value("nonexistent.setting")


def test_registry_rejects_duplicate_and_type_mismatch() -> None:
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
    registry.register(sample)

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


def test_registry_returns_defensive_copy_for_list_defaults() -> None:
    registry = ConfigRegistry()
    registry.register(
        ConfigDeclaration(
            name="upload.allowed_types",
            description="允许上传的文件扩展名",
            value_type=ConfigValueType.STR_LIST,
            default=["xlsx", "csv"],
            allow_tenant_override=True,
            sensitive=False,
            stricter_direction=StricterDirection.SUBSET,
        )
    )
    first = registry.get_value("upload.allowed_types")
    assert isinstance(first, list)
    first.append("exe")
    assert registry.get_value("upload.allowed_types") == ["xlsx", "csv"]
    assert CONFIG_REGISTRY.get_value(PAGE_SIZE_MAX_KEY) == 100
