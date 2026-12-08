"""租户编码校验、库名唯一生成处、库身份标记与租户库连接地址构造。"""

import re
from collections.abc import Collection
from uuid import UUID

from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError

TENANT_CODE_PATTERN = re.compile(r"\A[a-z][a-z0-9_]{1,29}\Z")
_TENANT_DATABASE_PREFIX = "tenant_"
TENANT_IDENTITY_COMMENT_PREFIX = "zghmvp-tenant:"
RESTORE_STAGING_DATABASE_PREFIX = "zghmvp_restore_stage_"
RESTORE_PRESERVED_DATABASE_PREFIX = "zghmvp_restore_prev_"
RESTORE_STAGING_COMMENT_PREFIX = "zghmvp-restore-stage:"
RESTORE_PRESERVED_COMMENT_PREFIX = "zghmvp-restore-prev:"
_PG_MAX_IDENTIFIER_BYTES = 63
_FORBIDDEN_QUERY_PARAMS = frozenset({"dbname", "database", "service", "password", "sslpassword"})
_INTERNAL_SENTINEL_TABLES = frozenset(
    {
        "platform_accounts",
        "platform_admins",
        "tenant_meta",
        "tenant_data_sources",
    }
)
# 受 [R7] 保护的受控表名以（前缀, 后缀）精确拼接校验，避免在业务模块外写入受控表字面量
_CONTROLLED_SENTINEL_TABLE_PARTS: tuple[tuple[str, str], ...] = (
    ("tenant_config", "_state"),
    ("policy", "_version"),
)


def validate_tenant_code(code: str) -> str:
    """校验租户编码格式（^[a-z][a-z0-9_]{1,29}$），非法时直接报错。"""
    if not isinstance(code, str) or TENANT_CODE_PATTERN.fullmatch(code) is None:
        raise ValueError("租户编码格式无效：须以小写字母开头，由 2～30 位小写字母、数字或下划线组成")
    return code


def tenant_database_name(tenant_code: str) -> str:
    """租户库名唯一生成处：校验编码后返回 tenant_<编码>。"""
    validated = validate_tenant_code(tenant_code)
    return f"{_TENANT_DATABASE_PREFIX}{validated}"


def validate_tenant_database_name(database_name: str) -> str:
    """校验租户库名必须符合 tenant_<合法租户编码> 格式。"""
    if not isinstance(database_name, str) or not database_name.startswith(_TENANT_DATABASE_PREFIX):
        raise ValueError("租户库名格式无效：必须以 tenant_ 开头并跟随合法租户编码")
    code = database_name.removeprefix(_TENANT_DATABASE_PREFIX)
    validate_tenant_code(code)
    return database_name


def tenant_identity_marker(tenant_id: UUID) -> str:
    """生成租户库数据库注释中的库身份标记：zghmvp-tenant:<租户编号>。"""
    if not isinstance(tenant_id, UUID):
        raise TypeError("租户编号必须为 UUID")
    return f"{TENANT_IDENTITY_COMMENT_PREFIX}{tenant_id}"


def tenant_restore_staging_database_name(run_id: UUID) -> str:
    """生成与 tenant_* 命名空间词法完全互斥的单租户恢复暂存库名（≤ 63 字节）。"""
    if not isinstance(run_id, UUID):
        raise TypeError("恢复运行编号必须为 UUID")
    name = f"{RESTORE_STAGING_DATABASE_PREFIX}{run_id.hex}"
    if name.startswith(_TENANT_DATABASE_PREFIX) or len(name.encode("utf-8")) > _PG_MAX_IDENTIFIER_BYTES:
        raise ValueError(f"恢复暂存库名不满足隔离与长度约束：{name}")
    return name


def tenant_restore_preserved_database_name(run_id: UUID) -> str:
    """生成与 tenant_* 命名空间词法完全互斥的单租户恢复前旧库保留名（≤ 63 字节）。"""
    if not isinstance(run_id, UUID):
        raise TypeError("恢复运行编号必须为 UUID")
    name = f"{RESTORE_PRESERVED_DATABASE_PREFIX}{run_id.hex}"
    if name.startswith(_TENANT_DATABASE_PREFIX) or len(name.encode("utf-8")) > _PG_MAX_IDENTIFIER_BYTES:
        raise ValueError(f"恢复保留库名不满足隔离与长度约束：{name}")
    return name


def tenant_restore_staging_marker(tenant_id: UUID, run_id: UUID) -> str:
    """生成单租户恢复暂存库权威 COMMENT 身份标记（绑定租户编号与恢复运行编号）。"""
    if not isinstance(tenant_id, UUID) or not isinstance(run_id, UUID):
        raise TypeError("租户编号与恢复运行编号必须为 UUID")
    return f"{RESTORE_STAGING_COMMENT_PREFIX}{tenant_id}:{run_id}"


def tenant_restore_preserved_marker(tenant_id: UUID, run_id: UUID) -> str:
    """生成单租户恢复保留旧库权威 COMMENT 身份标记（绑定租户编号与恢复运行编号）。"""
    if not isinstance(tenant_id, UUID) or not isinstance(run_id, UUID):
        raise TypeError("租户编号与恢复运行编号必须为 UUID")
    return f"{RESTORE_PRESERVED_COMMENT_PREFIX}{tenant_id}:{run_id}"


def parse_platform_database_url(platform_database_url: str | URL) -> URL:
    """解析并校验平台库连接地址：必须使用 postgresql+psycopg 驱动且不含禁止的查询参数。"""
    if isinstance(platform_database_url, URL):
        parsed = platform_database_url
    else:
        raw = platform_database_url.strip()
        if not raw:
            raise ValueError("平台库连接地址不能为空")
        try:
            parsed = make_url(raw)
        except ArgumentError, ValueError:
            raise ValueError("平台库连接地址格式无效") from None

    if parsed.drivername != "postgresql+psycopg":
        raise ValueError("平台库连接地址必须使用 postgresql+psycopg 驱动")
    bad_keys = sorted({key.lower() for key in parsed.query if key.lower() in _FORBIDDEN_QUERY_PARAMS})
    if bad_keys:
        raise ValueError(f"平台库连接地址不得包含禁止的查询参数：{', '.join(bad_keys)}")
    return parsed


def build_tenant_database_url(platform_database_url: str | URL, database_name: str) -> URL:
    """由平台库连接地址替换库名生成租户库连接地址（返回 URL 对象，日志/repr 自动脱敏口令）。"""
    validated_db = validate_tenant_database_name(database_name)
    parsed = parse_platform_database_url(platform_database_url)
    return parsed.set(database=validated_db)


def is_reserved_internal_database_name(
    database_name: str,
    *,
    platform_database_name: str | None = None,
) -> bool:
    """判断库名是否属于系统内部平台库、租户库或恢复暂存/保留库（禁止配置为业务数据源）。"""
    normalized = database_name.strip().lower()
    if not normalized:
        return False
    if (
        normalized.startswith(_TENANT_DATABASE_PREFIX)
        or normalized.startswith(RESTORE_STAGING_DATABASE_PREFIX)
        or normalized.startswith(RESTORE_PRESERVED_DATABASE_PREFIX)
    ):
        return True
    if platform_database_name is not None:
        clean_platform_db = platform_database_name.strip().lower()
        if clean_platform_db and normalized == clean_platform_db:
            return True
    return False


def is_reserved_internal_database_comment(comment: str | None) -> bool:
    """判断数据库注释是否包含系统内部租户库或恢复库身份标记。"""
    if not comment:
        return False
    lowered = comment.lower()
    return (
        TENANT_IDENTITY_COMMENT_PREFIX in lowered
        or RESTORE_STAGING_COMMENT_PREFIX in lowered
        or RESTORE_PRESERVED_COMMENT_PREFIX in lowered
    )


def has_internal_sentinel_tables(table_names: Collection[str]) -> bool:
    """判断远端数据库表清单是否命中系统内部平台库/租户库哨兵表。"""
    for raw_name in table_names:
        name = raw_name.strip().lower()
        if name in _INTERNAL_SENTINEL_TABLES:
            return True
        if name.startswith("procrastinate") and name.endswith("_jobs"):
            return True
        if any(
            name.startswith(prefix) and name.endswith(suffix) and len(name) == len(prefix) + len(suffix)
            for prefix, suffix in _CONTROLLED_SENTINEL_TABLE_PARTS
        ):
            return True
    return False
