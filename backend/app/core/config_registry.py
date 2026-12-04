"""代码级配置声明登记表：统一声明系统参数元数据与默认值，读取未登记项直接报错。"""

from dataclasses import dataclass
from enum import StrEnum

type ConfigValue = int | bool | str

PAGE_SIZE_MAX_KEY = "pagination.page_size_max"


class ConfigValueType(StrEnum):
    INT = "int"
    BOOL = "bool"
    STR = "str"


class StricterDirection(StrEnum):
    """安全类配置允许租户覆盖时的“更严”方向。"""

    NONE = "none"
    HIGHER = "higher"
    LOWER = "lower"
    SUBSET = "subset"


class ConfigRegistryError(ValueError):
    """配置声明登记表错误。"""


class UnknownConfigError(ConfigRegistryError):
    """读取未登记配置项时抛出的 Fail-Fast 错误。"""


@dataclass(frozen=True)
class ConfigDeclaration:
    name: str
    description: str
    value_type: ConfigValueType
    default: ConfigValue
    allow_tenant_override: bool
    sensitive: bool
    stricter_direction: StricterDirection


def _matches_value_type(value_type: ConfigValueType, value: object) -> bool:
    if value_type is ConfigValueType.BOOL:
        return isinstance(value, bool)
    if value_type is ConfigValueType.INT:
        return isinstance(value, int) and not isinstance(value, bool)
    return isinstance(value, str)


class ConfigRegistry:
    def __init__(self) -> None:
        self._declarations: dict[str, ConfigDeclaration] = {}

    def register(self, declaration: ConfigDeclaration) -> ConfigDeclaration:
        if not declaration.name.strip():
            raise ConfigRegistryError("配置项名称不能为空")
        if not declaration.description.strip():
            raise ConfigRegistryError(f"配置项 {declaration.name} 必须提供中文说明")
        if declaration.name in self._declarations:
            raise ConfigRegistryError(f"配置项已登记：{declaration.name}")
        if not _matches_value_type(declaration.value_type, declaration.default):
            raise ConfigRegistryError(
                f"配置项 {declaration.name} 默认值类型不匹配：声明为 {declaration.value_type.value}"
            )
        self._declarations[declaration.name] = declaration
        return declaration

    def get_declaration(self, name: str) -> ConfigDeclaration:
        declaration = self._declarations.get(name)
        if declaration is None:
            raise UnknownConfigError(f"未登记的配置项：{name}")
        return declaration

    def get_value(self, name: str) -> ConfigValue:
        return self.get_declaration(name).default

    def list_declarations(self) -> tuple[ConfigDeclaration, ...]:
        return tuple(self._declarations.values())


CONFIG_REGISTRY = ConfigRegistry()

# 本工单（T1）仅登记 page_size 全站上限作为配置声明样例；其余系统参数由使用它们的工单登记
CONFIG_REGISTRY.register(
    ConfigDeclaration(
        name=PAGE_SIZE_MAX_KEY,
        description="列表分页每页条数全站上限（默认每页 20 条，超出上限按上限截断）",
        value_type=ConfigValueType.INT,
        default=100,
        allow_tenant_override=False,
        sensitive=False,
        stricter_direction=StricterDirection.NONE,
    )
)


def register_config(declaration: ConfigDeclaration) -> ConfigDeclaration:
    return CONFIG_REGISTRY.register(declaration)


def get_config_declaration(name: str) -> ConfigDeclaration:
    return CONFIG_REGISTRY.get_declaration(name)


def get_config_value(name: str) -> ConfigValue:
    return CONFIG_REGISTRY.get_value(name)


def list_config_declarations() -> tuple[ConfigDeclaration, ...]:
    return CONFIG_REGISTRY.list_declarations()
