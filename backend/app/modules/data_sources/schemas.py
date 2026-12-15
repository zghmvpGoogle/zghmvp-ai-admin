"""租户只读业务数据源管理接口入参与出参模型（绝不返回明文或密文密码）。"""

from datetime import datetime
from typing import Final
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.db.tenant.data_sources import DataSourceDbKind, DataSourceSslMode, DataSourceStatus
from app.engine.analytics.identifiers import IDENTIFIER_PATTERN
from app.modules.data_sources.connector import validate_single_pg_host

DATA_SOURCE_CODE_PATTERN: Final[str] = r"^[a-z][a-z0-9_-]{1,31}$"
MAX_ALLOWED_TABLES: Final[int] = 200


def _strip_required(value: str, *, field_label: str, max_length: int) -> str:
    if "\x00" in value:
        raise ValueError(f"{field_label}不能包含非法空字符")
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_label}不能为空")
    if len(cleaned) > max_length:
        raise ValueError(f"{field_label}长度不能超过 {max_length} 个字符")
    return cleaned


def _strip_optional(value: str | None, *, field_label: str, max_length: int) -> str | None:
    if value is None:
        return None
    if "\x00" in value:
        raise ValueError(f"{field_label}不能包含非法空字符")
    cleaned = value.strip()
    if not cleaned:
        return None
    if len(cleaned) > max_length:
        raise ValueError(f"{field_label}长度不能超过 {max_length} 个字符")
    return cleaned


def _validate_allowed_tables(tables: list[str]) -> list[str]:
    import re

    pattern = re.compile(IDENTIFIER_PATTERN)
    seen: set[str] = set()
    normalized: list[str] = []
    for raw in tables:
        if not isinstance(raw, str) or "\x00" in raw:
            raise ValueError("白名单表名必须为合法 SQL 标识符")
        name = raw.strip()
        if not name:
            continue
        if pattern.fullmatch(name) is None:
            raise ValueError(f"白名单表名格式无效（须为合法 SQL 标识符）：{name}")
        if name not in seen:
            seen.add(name)
            normalized.append(name)
    if len(normalized) > MAX_ALLOWED_TABLES:
        raise ValueError(f"单个数据源最多配置 {MAX_ALLOWED_TABLES} 张白名单表")
    return normalized


class ListDataSourcesQuery(BaseModel):
    """分页筛选业务数据源查询参数。"""

    model_config = ConfigDict(extra="forbid")

    keyword: str | None = Field(default=None, max_length=64, description="按编码、名称、主机或库名模糊检索")
    status: DataSourceStatus | None = Field(default=None, description="按启停状态筛选")
    page: int = Field(default=1, ge=1, description="页码（从 1 开始）")
    page_size: int = Field(default=20, ge=1, le=200, description="每页条数")


class DataSourceItem(BaseModel):
    """业务数据源展示模型（仅返回脱敏掩码与末四位，绝不暴露明文或密文密码）。"""

    model_config = ConfigDict(extra="forbid")

    id: UUID = Field(description="数据源唯一编号")
    code: str = Field(description="租户内唯一不可变编码")
    name: str = Field(description="数据源名称")
    description: str | None = Field(default=None, description="用途说明")
    db_kind: DataSourceDbKind = Field(
        description="只读数据源类型（支持 postgresql，三期将陆续开放 http_json / clickhouse_http / remote_file_https）"
    )
    host: str = Field(description="数据库主机地址")
    port: int = Field(description="数据库端口号")
    database_name: str = Field(description="业务数据库名")
    schema_name: str = Field(description="默认 Schema 名称")
    username: str = Field(description="只读数据库账号")
    password_masked: str = Field(description="脱敏展示的密码掩码（不暴露明文）")
    password_last4: str | None = Field(default=None, description="密码末四位（不足四位时为空）")
    ssl_mode: DataSourceSslMode = Field(description="SSL 连接模式")
    allowed_tables: list[str] = Field(default_factory=list, description="允许查询与结构探测的白名单表名清单")
    status: DataSourceStatus = Field(description="数据源状态：enabled / disabled")
    last_tested_at: datetime | None = Field(default=None, description="最近一次连接测试时间")
    last_test_ok: bool | None = Field(default=None, description="最近一次连接测试是否成功")
    last_test_message: str | None = Field(default=None, description="最近一次连接测试结果摘要")
    version: int = Field(ge=1, description="乐观锁版本号")
    created_by_employee_id: UUID | None = Field(default=None, description="创建人租户员工编号")
    created_at: datetime = Field(description="创建时间")
    updated_at: datetime = Field(description="最近更新时间")


class DataSourceListResponse(BaseModel):
    """分页查询业务数据源列表响应。"""

    model_config = ConfigDict(extra="forbid")

    items: list[DataSourceItem] = Field(description="当前页业务数据源清单")
    total: int = Field(ge=0, description="总记录数")
    page: int = Field(ge=1, description="当前页码")
    page_size: int = Field(ge=1, description="每页条数")


class CreateDataSourceRequest(BaseModel):
    """新建租户只读业务数据源入参。"""

    model_config = ConfigDict(extra="forbid")

    code: str = Field(pattern=DATA_SOURCE_CODE_PATTERN, description="租户内唯一数据源编码（创建后不可修改）")
    name: str = Field(min_length=1, max_length=64, description="数据源名称")
    description: str | None = Field(default=None, max_length=200, description="用途说明（可选）")
    db_kind: DataSourceDbKind = Field(
        default=DataSourceDbKind.POSTGRESQL,
        description="只读数据源类型（当前开放 postgresql，三期将陆续开放扩展只读连接器）",
    )
    host: str = Field(min_length=1, max_length=255, description="数据库主机地址")
    port: int = Field(default=5432, ge=1, le=65535, description="数据库端口号")
    database_name: str = Field(min_length=1, max_length=63, description="业务数据库名")
    schema_name: str = Field(
        default="public",
        pattern=IDENTIFIER_PATTERN,
        description="默认 Schema 名称（默认 public）",
    )
    username: str = Field(min_length=1, max_length=63, description="只读数据库账号")
    password: str = Field(min_length=1, max_length=256, description="只读数据库密码（服务端 AES-256-GCM 加密落库）")
    ssl_mode: DataSourceSslMode = Field(default=DataSourceSslMode.PREFER, description="SSL 连接模式")
    allowed_tables: list[str] = Field(default_factory=list, description="允许访问的业务表名白名单")

    @field_validator("name")
    @classmethod
    def _validate_name(cls, v: str) -> str:
        return _strip_required(v, field_label="数据源名称", max_length=64)

    @field_validator("description")
    @classmethod
    def _validate_description(cls, v: str | None) -> str | None:
        return _strip_optional(v, field_label="用途说明", max_length=200)

    @field_validator("host")
    @classmethod
    def _validate_host(cls, v: str) -> str:
        return validate_single_pg_host(_strip_required(v, field_label="数据库主机地址", max_length=255))

    @field_validator("database_name")
    @classmethod
    def _validate_database_name(cls, v: str) -> str:
        return _strip_required(v, field_label="业务数据库名", max_length=63)

    @field_validator("username")
    @classmethod
    def _validate_username(cls, v: str) -> str:
        return _strip_required(v, field_label="数据库账号", max_length=63)

    @field_validator("password")
    @classmethod
    def _validate_password(cls, v: str) -> str:
        if "\x00" in v or not v:
            raise ValueError("数据库密码不能为空或包含非法空字符")
        return v

    @field_validator("allowed_tables")
    @classmethod
    def _validate_tables(cls, v: list[str]) -> list[str]:
        return _validate_allowed_tables(v)


class UpdateDataSourceRequest(BaseModel):
    """编辑租户只读业务数据源入参（支持乐观锁；省略或空白密码时保留原加密密码）。"""

    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=1, description="预期乐观锁版本号")
    name: str = Field(min_length=1, max_length=64, description="数据源名称")
    description: str | None = Field(default=None, max_length=200, description="用途说明（可选）")
    host: str = Field(min_length=1, max_length=255, description="数据库主机地址")
    port: int = Field(ge=1, le=65535, description="数据库端口号")
    database_name: str = Field(min_length=1, max_length=63, description="业务数据库名")
    schema_name: str = Field(pattern=IDENTIFIER_PATTERN, description="默认 Schema 名称")
    username: str = Field(min_length=1, max_length=63, description="只读数据库账号")
    password: str | None = Field(
        default=None,
        max_length=256,
        description="新只读数据库密码（留空或不传表示保留原加密密码）",
    )
    ssl_mode: DataSourceSslMode = Field(description="SSL 连接模式")
    allowed_tables: list[str] = Field(default_factory=list, description="允许访问的业务表名白名单")

    @field_validator("name")
    @classmethod
    def _validate_name(cls, v: str) -> str:
        return _strip_required(v, field_label="数据源名称", max_length=64)

    @field_validator("description")
    @classmethod
    def _validate_description(cls, v: str | None) -> str | None:
        return _strip_optional(v, field_label="用途说明", max_length=200)

    @field_validator("host")
    @classmethod
    def _validate_host(cls, v: str) -> str:
        return validate_single_pg_host(_strip_required(v, field_label="数据库主机地址", max_length=255))

    @field_validator("database_name")
    @classmethod
    def _validate_database_name(cls, v: str) -> str:
        return _strip_required(v, field_label="业务数据库名", max_length=63)

    @field_validator("username")
    @classmethod
    def _validate_username(cls, v: str) -> str:
        return _strip_required(v, field_label="数据库账号", max_length=63)

    @field_validator("password")
    @classmethod
    def _validate_password(cls, v: str | None) -> str | None:
        if v is None:
            return None
        if "\x00" in v:
            raise ValueError("数据库密码不能包含非法空字符")
        if v == "" or not v.strip():
            return None
        return v

    @field_validator("allowed_tables")
    @classmethod
    def _validate_tables(cls, v: list[str]) -> list[str]:
        return _validate_allowed_tables(v)


class DataSourceVersionRequest(BaseModel):
    """数据源启停状态切换入参（携带乐观锁版本号）。"""

    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=1, description="预期乐观锁版本号")


class PreviewDataSourceConnectionRequest(BaseModel):
    """未保存表单的临时只读连接测试入参（不落库、不记录明文凭据）。"""

    model_config = ConfigDict(extra="forbid")

    data_source_id: UUID | None = Field(
        default=None,
        description="编辑已有数据源且未重填密码时传入，用于复用已加密存储的密码进行连通性预检",
    )
    host: str = Field(min_length=1, max_length=255, description="数据库主机地址")
    port: int = Field(default=5432, ge=1, le=65535, description="数据库端口号")
    database_name: str = Field(min_length=1, max_length=63, description="业务数据库名")
    schema_name: str = Field(
        default="public",
        pattern=IDENTIFIER_PATTERN,
        description="默认 Schema 名称",
    )
    username: str = Field(min_length=1, max_length=63, description="只读数据库账号")
    password: str | None = Field(default=None, max_length=256, description="待测连接密码（编辑态复用已有密码时可留空）")
    ssl_mode: DataSourceSslMode = Field(default=DataSourceSslMode.PREFER, description="SSL 连接模式")

    @field_validator("host")
    @classmethod
    def _validate_host(cls, v: str) -> str:
        return validate_single_pg_host(_strip_required(v, field_label="数据库主机地址", max_length=255))

    @field_validator("database_name")
    @classmethod
    def _validate_database_name(cls, v: str) -> str:
        return _strip_required(v, field_label="业务数据库名", max_length=63)

    @field_validator("username")
    @classmethod
    def _validate_username(cls, v: str) -> str:
        return _strip_required(v, field_label="数据库账号", max_length=63)

    @field_validator("password")
    @classmethod
    def _validate_password(cls, v: str | None) -> str | None:
        if v is None:
            return None
        if "\x00" in v:
            raise ValueError("数据库密码不能包含非法空字符")
        if not v.strip():
            return None
        return v


class DataSourceConnectionTestResponse(BaseModel):
    """只读连接测试结果响应。"""

    model_config = ConfigDict(extra="forbid")

    ok: bool = Field(description="只读连接测试是否成功")
    latency_ms: int = Field(ge=0, description="连接测试耗时（毫秒）")
    server_version: str | None = Field(default=None, description="目标 PostgreSQL 服务版本摘要")
    message: str = Field(description="中文结果说明（已脱敏，不含凭据）")
    tested_at: datetime = Field(description="本次测试执行时间")


class DataSourceColumnSchema(BaseModel):
    """白名单表内单个字段结构信息。"""

    model_config = ConfigDict(extra="forbid")

    column_name: str = Field(description="列名")
    data_type: str = Field(description="SQL 标准数据类型")
    udt_name: str = Field(description="PostgreSQL 底层类型名")
    is_nullable: bool = Field(description="是否允许为空")
    ordinal_position: int = Field(ge=1, description="列序号")


class DataSourceTableSchema(BaseModel):
    """白名单表结构探测结果。"""

    model_config = ConfigDict(extra="forbid")

    table_name: str = Field(description="白名单表名")
    exists_in_schema: bool = Field(description="该表在目标 Schema 中是否存在")
    columns: list[DataSourceColumnSchema] = Field(default_factory=list, description="字段清单")


class DataSourceTablesResponse(BaseModel):
    """数据源白名单表/列结构探测响应（严格限制于 schema_name 与 allowed_tables）。"""

    model_config = ConfigDict(extra="forbid")

    data_source_id: UUID = Field(description="数据源唯一编号")
    schema_name: str = Field(description="探测目标 Schema 名称")
    allowed_tables: list[str] = Field(default_factory=list, description="当前配置的白名单表清单")
    tables: list[DataSourceTableSchema] = Field(default_factory=list, description="白名单表结构明细")
