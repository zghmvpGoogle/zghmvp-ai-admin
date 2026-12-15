"""租户库只读业务数据源 ORM 模型（连接凭据 AES-256-GCM 加密存储，严禁明文落库）。"""

from datetime import datetime
from enum import StrEnum
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.tenant.base import TenantBase


class DataSourceDbKind(StrEnum):
    """业务数据源只读连接器类型（一期 PostgreSQL + 三期扩展只读 HTTP JSON / ClickHouse HTTP / 远程文件）。"""

    POSTGRESQL = "postgresql"
    HTTP_JSON = "http_json"
    CLICKHOUSE_HTTP = "clickhouse_http"
    REMOTE_FILE_HTTPS = "remote_file_https"


class DataSourceSslMode(StrEnum):
    """PostgreSQL SSL 连接模式。"""

    DISABLE = "disable"
    PREFER = "prefer"
    REQUIRE = "require"


class DataSourceStatus(StrEnum):
    """业务数据源启停状态。"""

    ENABLED = "enabled"
    DISABLED = "disabled"


class TenantDataSource(TenantBase):
    """租户只读业务数据源：存储加密连接凭据、白名单表清单与最近只读连通性测试结果。"""

    __tablename__ = "tenant_data_sources"
    __table_args__ = (
        UniqueConstraint("code"),
        CheckConstraint("code ~ '^[a-z][a-z0-9_-]{1,31}$'", name="code_format"),
        CheckConstraint("btrim(name) <> '' AND char_length(name) <= 64", name="name_not_blank"),
        CheckConstraint(
            "description IS NULL OR (btrim(description) <> '' AND char_length(description) <= 200)",
            name="description_not_blank",
        ),
        CheckConstraint(
            "db_kind IN ('postgresql', 'http_json', 'clickhouse_http', 'remote_file_https')",
            name="db_kind",
        ),
        CheckConstraint("btrim(host) <> '' AND char_length(host) <= 255", name="host_not_blank"),
        CheckConstraint("port >= 1 AND port <= 65535", name="port_range"),
        CheckConstraint(
            "btrim(database_name) <> '' AND char_length(database_name) <= 63",
            name="database_name_not_blank",
        ),
        CheckConstraint("schema_name ~ '^[A-Za-z_][A-Za-z0-9_]{0,62}$'", name="schema_name_format"),
        CheckConstraint("btrim(username) <> '' AND char_length(username) <= 63", name="username_not_blank"),
        CheckConstraint("octet_length(encrypted_password) > 0", name="encrypted_password_non_empty"),
        CheckConstraint(
            "password_last4 IS NULL OR char_length(password_last4) = 4",
            name="password_last4_len",
        ),
        CheckConstraint("ssl_mode IN ('disable', 'prefer', 'require')", name="ssl_mode"),
        CheckConstraint("jsonb_typeof(allowed_tables) = 'array'", name="allowed_tables_array"),
        CheckConstraint("status IN ('enabled', 'disabled')", name="status"),
        CheckConstraint(
            "last_test_message IS NULL OR char_length(last_test_message) <= 255",
            name="last_test_message_len",
        ),
        CheckConstraint("version >= 1", name="version_positive"),
        Index("ix_tenant_data_sources_status", "status"),
        Index("ix_tenant_data_sources_created_at", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    code: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    description: Mapped[str | None] = mapped_column(String(200), nullable=True)
    db_kind: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default=DataSourceDbKind.POSTGRESQL.value,
        server_default=text("'postgresql'"),
    )
    host: Mapped[str] = mapped_column(String(255), nullable=False)
    port: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=5432,
        server_default=text("5432"),
    )
    database_name: Mapped[str] = mapped_column(String(63), nullable=False)
    schema_name: Mapped[str] = mapped_column(
        String(63),
        nullable=False,
        default="public",
        server_default=text("'public'"),
    )
    username: Mapped[str] = mapped_column(String(63), nullable=False)
    encrypted_password: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    password_last4: Mapped[str | None] = mapped_column(String(4), nullable=True)
    ssl_mode: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=DataSourceSslMode.PREFER.value,
        server_default=text("'prefer'"),
    )
    allowed_tables: Mapped[list[str]] = mapped_column(
        JSONB,
        nullable=False,
        default=list,
        server_default=text("'[]'::jsonb"),
    )
    status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=DataSourceStatus.ENABLED.value,
        server_default=text("'enabled'"),
    )
    last_tested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_test_ok: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    last_test_message: Mapped[str | None] = mapped_column(String(255), nullable=True)
    version: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1,
        server_default=text("1"),
    )
    created_by_employee_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class TenantDataSourceConnector(TenantBase):
    """三期扩展只读连接器附加配置（1:1 绑定 tenant_data_sources，仅存非密连接参数，凭据仍走 encrypted_password）。"""

    __tablename__ = "tenant_data_source_connectors"
    __table_args__ = (CheckConstraint("jsonb_typeof(connector_config) = 'object'", name="connector_config_object"),)

    data_source_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("tenant_data_sources.id", ondelete="CASCADE"),
        primary_key=True,
    )
    connector_config: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )
