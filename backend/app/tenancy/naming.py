"""租户编码校验、库名唯一生成处、库身份标记与租户库连接地址构造。"""

import re
from uuid import UUID

from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError

TENANT_CODE_PATTERN = re.compile(r"\A[a-z][a-z0-9_]{1,29}\Z")
_TENANT_DATABASE_PREFIX = "tenant_"
TENANT_IDENTITY_COMMENT_PREFIX = "zghmvp-tenant:"
_FORBIDDEN_QUERY_PARAMS = frozenset({"dbname", "database", "service", "password", "sslpassword"})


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
