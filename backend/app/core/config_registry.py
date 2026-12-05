"""代码级配置声明登记表：统一声明系统参数元数据与默认值，读取未登记项直接报错。"""

from dataclasses import dataclass
from enum import StrEnum

type ConfigValue = int | bool | str

PAGE_SIZE_MAX_KEY = "pagination.page_size_max"
PASSWORD_MIN_LENGTH_KEY = "security.password_min_length"
PASSWORD_MAX_LENGTH_KEY = "security.password_max_length"
PASSWORD_MIN_CHAR_CLASSES_KEY = "security.password_min_char_classes"
PASSWORD_FORBID_USERNAME_KEY = "security.password_forbid_username"
PASSWORD_FORBID_SAME_AS_CURRENT_KEY = "security.password_forbid_same_as_current"
LOGIN_MAX_FAILURES_KEY = "security.login_max_failures"
LOGIN_FAILURE_WINDOW_SECONDS_KEY = "security.login_failure_window_seconds"
LOGIN_LOCKOUT_SECONDS_KEY = "security.login_lockout_seconds"
SESSION_ACCESS_TOKEN_TTL_SECONDS_KEY = "session.access_token_ttl_seconds"
SESSION_IDLE_TIMEOUT_SECONDS_KEY = "session.idle_timeout_seconds"
SESSION_ABSOLUTE_TIMEOUT_SECONDS_KEY = "session.absolute_timeout_seconds"
TENANT_POOL_SIZE_KEY = "tenancy.tenant_pool_size"
TENANT_POOL_MAX_OVERFLOW_KEY = "tenancy.tenant_pool_max_overflow"
WORKER_CONCURRENCY_KEY = "tasks.worker_concurrency"
OUTBOX_RELAY_INTERVAL_SECONDS_KEY = "tasks.outbox_relay_interval_seconds"
OUTBOX_RELAY_BATCH_SIZE_KEY = "tasks.outbox_relay_batch_size"
GRANTS_CACHE_MAX_ENTRIES_KEY = "auth.grants_cache_max_entries"
POLICY_CALIBRATION_INTERVAL_SECONDS_KEY = "auth.policy_calibration_interval_seconds"
USERS_TRANSFER_REVOKE_OLD_ROLES_KEY = "users.transfer_revoke_old_roles"
EXPORT_SYNC_MAX_ROWS_KEY = "export.sync_max_rows"
EXPORT_ASYNC_MAX_ROWS_KEY = "export.async_max_rows"
EXPORT_FILE_RETENTION_DAYS_KEY = "export.file_retention_days"

DEFAULT_LOGIN_MAX_FAILURES = 5
DEFAULT_LOGIN_FAILURE_WINDOW_SECONDS = 900
DEFAULT_LOGIN_LOCKOUT_SECONDS = 900
DEFAULT_TENANT_POOL_SIZE = 3
DEFAULT_TENANT_POOL_MAX_OVERFLOW = 2
DEFAULT_OUTBOX_RELAY_INTERVAL_SECONDS = 5
MIN_OUTBOX_RELAY_INTERVAL_SECONDS = 1
MAX_OUTBOX_RELAY_INTERVAL_SECONDS = 60
DEFAULT_OUTBOX_RELAY_BATCH_SIZE = 100
MIN_OUTBOX_RELAY_BATCH_SIZE = 10
MAX_OUTBOX_RELAY_BATCH_SIZE = 1000
DEFAULT_GRANTS_CACHE_MAX_ENTRIES = 5000
MIN_GRANTS_CACHE_MAX_ENTRIES = 100
MAX_GRANTS_CACHE_MAX_ENTRIES = 100000
DEFAULT_POLICY_CALIBRATION_INTERVAL_SECONDS = 30
MIN_POLICY_CALIBRATION_INTERVAL_SECONDS = 5
MAX_POLICY_CALIBRATION_INTERVAL_SECONDS = 300
DEFAULT_USERS_TRANSFER_REVOKE_OLD_ROLES = True
DEFAULT_EXPORT_SYNC_MAX_ROWS = 2000
MIN_EXPORT_SYNC_MAX_ROWS = 100
MAX_EXPORT_SYNC_MAX_ROWS = 5000
DEFAULT_EXPORT_ASYNC_MAX_ROWS = 100000
MIN_EXPORT_ASYNC_MAX_ROWS = 5000
MAX_EXPORT_ASYNC_MAX_ROWS = 200000
DEFAULT_EXPORT_FILE_RETENTION_DAYS = 7
MIN_EXPORT_FILE_RETENTION_DAYS = 1
MAX_EXPORT_FILE_RETENTION_DAYS = 30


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

# 系统参数默认声明（分页上限 + Q7 密码策略/登录锁定/会话超时 + 租户连接池 + 平台队列并发；其余参数随所属工单逐步登记）
for _default_declaration in (
    ConfigDeclaration(
        name=PAGE_SIZE_MAX_KEY,
        description="列表分页每页条数全站上限（默认每页 20 条，超出上限按上限截断）",
        value_type=ConfigValueType.INT,
        default=100,
        allow_tenant_override=False,
        sensitive=False,
        stricter_direction=StricterDirection.NONE,
    ),
    ConfigDeclaration(
        name=PASSWORD_MIN_LENGTH_KEY,
        description="密码最小长度（字符数，租户覆盖只可调大不可调小）",
        value_type=ConfigValueType.INT,
        default=10,
        allow_tenant_override=True,
        sensitive=False,
        stricter_direction=StricterDirection.HIGHER,
    ),
    ConfigDeclaration(
        name=PASSWORD_MAX_LENGTH_KEY,
        description="密码最大长度（字符数，全站统一上限，不允许租户覆盖）",
        value_type=ConfigValueType.INT,
        default=128,
        allow_tenant_override=False,
        sensitive=False,
        stricter_direction=StricterDirection.NONE,
    ),
    ConfigDeclaration(
        name=PASSWORD_MIN_CHAR_CLASSES_KEY,
        description="密码至少包含的字符类别数（大写字母、小写字母、数字、符号四类，租户覆盖只可调严）",
        value_type=ConfigValueType.INT,
        default=3,
        allow_tenant_override=True,
        sensitive=False,
        stricter_direction=StricterDirection.HIGHER,
    ),
    ConfigDeclaration(
        name=PASSWORD_FORBID_USERNAME_KEY,
        description="是否禁止密码包含用户名（不区分大小写，全站强制开启）",
        value_type=ConfigValueType.BOOL,
        default=True,
        allow_tenant_override=False,
        sensitive=False,
        stricter_direction=StricterDirection.NONE,
    ),
    ConfigDeclaration(
        name=PASSWORD_FORBID_SAME_AS_CURRENT_KEY,
        description="是否禁止新密码与当前密码相同（全站强制开启）",
        value_type=ConfigValueType.BOOL,
        default=True,
        allow_tenant_override=False,
        sensitive=False,
        stricter_direction=StricterDirection.NONE,
    ),
    ConfigDeclaration(
        name=LOGIN_MAX_FAILURES_KEY,
        description="登录连续失败锁定阈值（次，默认 5 次，租户覆盖只可调小不可调大）",
        value_type=ConfigValueType.INT,
        default=DEFAULT_LOGIN_MAX_FAILURES,
        allow_tenant_override=True,
        sensitive=False,
        stricter_direction=StricterDirection.LOWER,
    ),
    ConfigDeclaration(
        name=LOGIN_FAILURE_WINDOW_SECONDS_KEY,
        description="登录连续失败统计窗口（秒，默认 15 分钟，超窗重置计数，租户覆盖只可调长不可调短）",
        value_type=ConfigValueType.INT,
        default=DEFAULT_LOGIN_FAILURE_WINDOW_SECONDS,
        allow_tenant_override=True,
        sensitive=False,
        stricter_direction=StricterDirection.HIGHER,
    ),
    ConfigDeclaration(
        name=LOGIN_LOCKOUT_SECONDS_KEY,
        description="登录连续失败锁定时长（秒，默认 15 分钟，租户覆盖只可调长不可调短）",
        value_type=ConfigValueType.INT,
        default=DEFAULT_LOGIN_LOCKOUT_SECONDS,
        allow_tenant_override=True,
        sensitive=False,
        stricter_direction=StricterDirection.HIGHER,
    ),
    ConfigDeclaration(
        name=SESSION_ACCESS_TOKEN_TTL_SECONDS_KEY,
        description="访问令牌有效期（秒，默认 15 分钟，租户覆盖只可调短不可调长）",
        value_type=ConfigValueType.INT,
        default=900,
        allow_tenant_override=True,
        sensitive=False,
        stricter_direction=StricterDirection.LOWER,
    ),
    ConfigDeclaration(
        name=SESSION_IDLE_TIMEOUT_SECONDS_KEY,
        description="会话空闲超时时间（秒，默认 8 小时，租户覆盖只可调短不可调长）",
        value_type=ConfigValueType.INT,
        default=28800,
        allow_tenant_override=True,
        sensitive=False,
        stricter_direction=StricterDirection.LOWER,
    ),
    ConfigDeclaration(
        name=SESSION_ABSOLUTE_TIMEOUT_SECONDS_KEY,
        description="会话绝对超时时间（秒，默认 7 天，租户覆盖只可调短不可调长）",
        value_type=ConfigValueType.INT,
        default=604800,
        allow_tenant_override=True,
        sensitive=False,
        stricter_direction=StricterDirection.LOWER,
    ),
    ConfigDeclaration(
        name=TENANT_POOL_SIZE_KEY,
        description="单个租户库每进程连接池常驻连接数（平台级，不允许租户覆盖）",
        value_type=ConfigValueType.INT,
        default=DEFAULT_TENANT_POOL_SIZE,
        allow_tenant_override=False,
        sensitive=False,
        stricter_direction=StricterDirection.NONE,
    ),
    ConfigDeclaration(
        name=TENANT_POOL_MAX_OVERFLOW_KEY,
        description="单个租户库每进程连接池最大溢出连接数（平台级，不允许租户覆盖）",
        value_type=ConfigValueType.INT,
        default=DEFAULT_TENANT_POOL_MAX_OVERFLOW,
        allow_tenant_override=False,
        sensitive=False,
        stricter_direction=StricterDirection.NONE,
    ),
    ConfigDeclaration(
        name=WORKER_CONCURRENCY_KEY,
        description="平台任务队列 worker 默认并发任务数",
        value_type=ConfigValueType.INT,
        default=4,
        allow_tenant_override=False,
        sensitive=False,
        stricter_direction=StricterDirection.NONE,
    ),
    ConfigDeclaration(
        name=OUTBOX_RELAY_INTERVAL_SECONDS_KEY,
        description="租户发件箱转交循环轮询间隔（秒，允许范围 1–60，平台级，不允许租户覆盖）",
        value_type=ConfigValueType.INT,
        default=DEFAULT_OUTBOX_RELAY_INTERVAL_SECONDS,
        allow_tenant_override=False,
        sensitive=False,
        stricter_direction=StricterDirection.NONE,
    ),
    ConfigDeclaration(
        name=OUTBOX_RELAY_BATCH_SIZE_KEY,
        description="租户发件箱转交单批扫描条数（允许范围 10–1000，平台级，不允许租户覆盖）",
        value_type=ConfigValueType.INT,
        default=DEFAULT_OUTBOX_RELAY_BATCH_SIZE,
        allow_tenant_override=False,
        sensitive=False,
        stricter_direction=StricterDirection.NONE,
    ),
    ConfigDeclaration(
        name=GRANTS_CACHE_MAX_ENTRIES_KEY,
        description=(
            "有效授权进程内缓存条目上限（按租户、员工与策略版本计，超出按最近最少使用淘汰；"
            "允许范围 100–100000，平台级，不允许租户覆盖）"
        ),
        value_type=ConfigValueType.INT,
        default=DEFAULT_GRANTS_CACHE_MAX_ENTRIES,
        allow_tenant_override=False,
        sensitive=False,
        stricter_direction=StricterDirection.NONE,
    ),
    ConfigDeclaration(
        name=POLICY_CALIBRATION_INTERVAL_SECONDS_KEY,
        description=(
            "授权策略版本周期校准间隔（秒，兜住租户库已提交但变更通知未发出的情况；"
            "允许范围 5–300，平台级，不允许租户覆盖）"
        ),
        value_type=ConfigValueType.INT,
        default=DEFAULT_POLICY_CALIBRATION_INTERVAL_SECONDS,
        allow_tenant_override=False,
        sensitive=False,
        stricter_direction=StricterDirection.NONE,
    ),
    ConfigDeclaration(
        name=USERS_TRANSFER_REVOKE_OLD_ROLES_KEY,
        description="员工调岗时是否默认回收原主部门域上的角色分配",
        value_type=ConfigValueType.BOOL,
        default=DEFAULT_USERS_TRANSFER_REVOKE_OLD_ROLES,
        allow_tenant_override=True,
        sensitive=False,
        stricter_direction=StricterDirection.NONE,
    ),
    ConfigDeclaration(
        name=EXPORT_SYNC_MAX_ROWS_KEY,
        description="正式导出同步生成最大行数上限（允许范围 100–5000，租户覆盖只可调小不可调大）",
        value_type=ConfigValueType.INT,
        default=DEFAULT_EXPORT_SYNC_MAX_ROWS,
        allow_tenant_override=True,
        sensitive=False,
        stricter_direction=StricterDirection.LOWER,
    ),
    ConfigDeclaration(
        name=EXPORT_ASYNC_MAX_ROWS_KEY,
        description="正式导出异步生成最大行数硬上限（允许范围 5000–200000，租户覆盖只可调小不可调大）",
        value_type=ConfigValueType.INT,
        default=DEFAULT_EXPORT_ASYNC_MAX_ROWS,
        allow_tenant_override=True,
        sensitive=False,
        stricter_direction=StricterDirection.LOWER,
    ),
    ConfigDeclaration(
        name=EXPORT_FILE_RETENTION_DAYS_KEY,
        description="正式导出文件留存天数（允许范围 1–30 天，租户覆盖只可调短不可调长）",
        value_type=ConfigValueType.INT,
        default=DEFAULT_EXPORT_FILE_RETENTION_DAYS,
        allow_tenant_override=True,
        sensitive=False,
        stricter_direction=StricterDirection.LOWER,
    ),
):
    CONFIG_REGISTRY.register(_default_declaration)


def register_config(declaration: ConfigDeclaration) -> ConfigDeclaration:
    return CONFIG_REGISTRY.register(declaration)


def get_config_declaration(name: str) -> ConfigDeclaration:
    return CONFIG_REGISTRY.get_declaration(name)


def get_config_value(name: str) -> ConfigValue:
    return CONFIG_REGISTRY.get_value(name)


def list_config_declarations() -> tuple[ConfigDeclaration, ...]:
    return CONFIG_REGISTRY.list_declarations()
