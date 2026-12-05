"""租户级系统参数覆盖值与配置版本状态 ORM 模型（租户库）。"""

from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    LargeBinary,
    SmallInteger,
    String,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.tenant.base import TenantBase


class TenantConfigOverride(TenantBase):
    """租户级系统参数覆盖值：没有行表示跟随平台值；普通值与密文二选一。"""

    __tablename__ = "tenant_config_overrides"
    __table_args__ = (
        CheckConstraint("btrim(key) <> ''", name="key_not_blank"),
        CheckConstraint(
            "(value_json IS NOT NULL) <> (secret_ciphertext IS NOT NULL)",
            name="value_xor_secret",
        ),
        CheckConstraint(
            "(secret_ciphertext IS NULL AND secret_last4 IS NULL) "
            "OR (secret_ciphertext IS NOT NULL AND secret_last4 IS NOT NULL "
            "AND char_length(secret_last4) >= 1 AND char_length(secret_last4) <= 4)",
            name="secret_last4_matches_ciphertext",
        ),
    )

    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    value_json: Mapped[object | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    secret_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    secret_last4: Mapped[str | None] = mapped_column(String(4), nullable=True)
    updated_by_account_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    updated_by_employee_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class TenantConfigState(TenantBase):
    """租户级系统参数配置版本号：全表恰好一行（迁移内插入初值 1），每次有效保存同事务递增。"""

    __tablename__ = "tenant_config_state"
    __table_args__ = (
        CheckConstraint("id = 1", name="single_row"),
        CheckConstraint("version >= 1", name="version_positive"),
    )

    id: Mapped[int] = mapped_column(
        SmallInteger,
        primary_key=True,
        default=1,
        server_default=text("1"),
    )
    version: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        default=1,
        server_default=text("1"),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )
