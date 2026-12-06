"""AI 平台库 ORM 模型（供应商、模型、场景默认路由、月度额度、预留、限流、日用量汇总）。"""

from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.ai_enums import (
    AiKeySource,
    AiProviderCode,
    AiQuotaReservationStatus,
    AiScene,
)
from app.db.platform.base import PlatformBase


def _enum_values(enum_cls: type[StrEnum]) -> list[str]:
    return [member.value for member in enum_cls]


class AiProvider(PlatformBase):
    """核准 AI 供应商平台配置（无行即未启用；正式地址在代码目录中固定，不入库）。"""

    __tablename__ = "ai_providers"
    __table_args__ = (
        CheckConstraint(
            "(provider_code = 'dev_local' AND dev_base_url IS NOT NULL AND btrim(dev_base_url) <> '') "
            "OR (provider_code <> 'dev_local' AND dev_base_url IS NULL)",
            name="dev_base_url_iff_dev_local",
        ),
        CheckConstraint(
            "(api_key_ciphertext IS NULL AND key_last4 IS NULL) "
            "OR (api_key_ciphertext IS NOT NULL AND key_last4 IS NOT NULL AND char_length(key_last4) = 4)",
            name="key_last4_iff_ciphertext",
        ),
        CheckConstraint("version >= 1", name="version_positive"),
    )

    provider_code: Mapped[AiProviderCode] = mapped_column(
        Enum(AiProviderCode, name="ai_provider_code", values_callable=_enum_values),
        primary_key=True,
    )
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    api_key_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    key_last4: Mapped[str | None] = mapped_column(String(4), nullable=True)
    dev_base_url: Mapped[str | None] = mapped_column(String(255), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    updated_by_account_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("platform_accounts.id", ondelete="RESTRICT"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class AiModel(PlatformBase):
    """平台维护的 AI 模型清单与每百万 Token 单价。"""

    __tablename__ = "ai_models"
    __table_args__ = (
        UniqueConstraint("provider_code", "model_name", name="uq_ai_models_provider_model_name"),
        CheckConstraint("model_name ~ '^[A-Za-z0-9._:/-]{1,100}$'", name="model_name_format"),
        CheckConstraint("btrim(display_name) <> '' AND char_length(display_name) <= 60", name="display_name_not_blank"),
        CheckConstraint("input_price_per_million >= 0", name="input_price_non_negative"),
        CheckConstraint("output_price_per_million >= 0", name="output_price_non_negative"),
        CheckConstraint("version >= 1", name="version_positive"),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        default=uuid4,
        server_default=text("gen_random_uuid()"),
    )
    provider_code: Mapped[AiProviderCode] = mapped_column(
        Enum(AiProviderCode, name="ai_provider_code", values_callable=_enum_values),
        nullable=False,
    )
    model_name: Mapped[str] = mapped_column(String(100), nullable=False)
    display_name: Mapped[str] = mapped_column(String(60), nullable=False)
    input_price_per_million: Mapped[Decimal] = mapped_column(
        Numeric(12, 4),
        nullable=False,
        default=Decimal("0"),
        server_default=text("0"),
    )
    output_price_per_million: Mapped[Decimal] = mapped_column(
        Numeric(12, 4),
        nullable=False,
        default=Decimal("0"),
        server_default=text("0"),
    )
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    created_by_account_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("platform_accounts.id", ondelete="RESTRICT"),
        nullable=True,
    )
    updated_by_account_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("platform_accounts.id", ondelete="RESTRICT"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class AiPlatformSceneRoute(PlatformBase):
    """平台 5 场景默认主备路由与默认提示词版本（无行即该场景未配置）。"""

    __tablename__ = "ai_platform_scene_routes"
    __table_args__ = (
        CheckConstraint("backup_model_id IS NULL OR primary_model_id <> backup_model_id", name="primary_ne_backup"),
        CheckConstraint("btrim(prompt_version) <> ''", name="prompt_version_not_blank"),
        CheckConstraint("version >= 1", name="version_positive"),
    )

    scene: Mapped[AiScene] = mapped_column(
        Enum(AiScene, name="ai_scene", values_callable=_enum_values),
        primary_key=True,
    )
    primary_model_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("ai_models.id", ondelete="RESTRICT"),
        nullable=False,
    )
    backup_model_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("ai_models.id", ondelete="RESTRICT"),
        nullable=True,
    )
    prompt_version: Mapped[str] = mapped_column(String(20), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    updated_by_account_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("platform_accounts.id", ondelete="RESTRICT"),
        nullable=True,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class AiQuotaMonth(PlatformBase):
    """租户自然月（Asia/Shanghai）平台 AI Token 额度台账（仅记平台额度来源）。"""

    __tablename__ = "ai_quota_months"
    __table_args__ = (
        CheckConstraint("EXTRACT(DAY FROM month) = 1", name="month_first_day"),
        CheckConstraint("reserved_tokens >= 0", name="reserved_non_negative"),
        CheckConstraint("used_tokens >= 0", name="used_non_negative"),
        CheckConstraint("used_cost_cny >= 0", name="cost_non_negative"),
        CheckConstraint("call_count >= 0", name="call_count_non_negative"),
        CheckConstraint("fallback_count >= 0", name="fallback_count_non_negative"),
    )

    tenant_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        primary_key=True,
    )
    month: Mapped[date] = mapped_column(Date, primary_key=True)
    reserved_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default=text("0"))
    used_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default=text("0"))
    used_cost_cny: Mapped[Decimal] = mapped_column(
        Numeric(14, 6),
        nullable=False,
        default=Decimal("0"),
        server_default=text("0"),
    )
    call_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    fallback_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class AiQuotaReservation(PlatformBase):
    """单次模型请求的平台额度预留流水（状态单向前进，受数据库触发器保护）。"""

    __tablename__ = "ai_quota_reservations"
    __table_args__ = (
        CheckConstraint("EXTRACT(DAY FROM month) = 1", name="month_first_day"),
        CheckConstraint("estimated_tokens >= 0", name="estimated_non_negative"),
        CheckConstraint("actual_tokens IS NULL OR actual_tokens >= 0", name="actual_non_negative"),
        Index(
            "ix_ai_quota_reservations_open_created_at",
            "created_at",
            postgresql_where=text("status = 'reserved'"),
        ),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        default=uuid4,
        server_default=text("gen_random_uuid()"),
    )
    tenant_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
    )
    month: Mapped[date] = mapped_column(Date, nullable=False)
    account_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("platform_accounts.id", ondelete="RESTRICT"),
        nullable=False,
    )
    run_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    scene: Mapped[AiScene] = mapped_column(
        Enum(AiScene, name="ai_scene", values_callable=_enum_values),
        nullable=False,
    )
    estimated_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False)
    status: Mapped[AiQuotaReservationStatus] = mapped_column(
        Enum(AiQuotaReservationStatus, name="ai_quota_reservation_status", values_callable=_enum_values),
        nullable=False,
        default=AiQuotaReservationStatus.RESERVED,
        server_default=text("'reserved'"),
    )
    actual_tokens: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AiRateEvent(PlatformBase):
    """租户单用户 60 秒滑窗限流事件记录（由周期任务清理 1 小时前旧行）。"""

    __tablename__ = "ai_rate_events"
    __table_args__ = (Index("ix_ai_rate_events_tenant_account_created", "tenant_id", "account_id", "created_at"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    tenant_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
    )
    account_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("platform_accounts.id", ondelete="RESTRICT"),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class AiUsageDaily(PlatformBase):
    """平台与租户 AI 用量统计日汇总表（6 列联合主键，唯一统计来源）。"""

    __tablename__ = "ai_usage_daily"
    __table_args__ = (
        CheckConstraint("call_count >= 0", name="call_count_non_negative"),
        CheckConstraint("fallback_count >= 0", name="fallback_count_non_negative"),
        CheckConstraint("error_count >= 0", name="error_count_non_negative"),
        CheckConstraint("input_tokens >= 0", name="input_tokens_non_negative"),
        CheckConstraint("output_tokens >= 0", name="output_tokens_non_negative"),
        CheckConstraint("cost_cny >= 0", name="cost_non_negative"),
    )

    tenant_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        primary_key=True,
    )
    usage_date: Mapped[date] = mapped_column(Date, primary_key=True)
    provider_code: Mapped[AiProviderCode] = mapped_column(
        Enum(AiProviderCode, name="ai_provider_code", values_callable=_enum_values),
        primary_key=True,
    )
    model_name: Mapped[str] = mapped_column(String(100), primary_key=True)
    scene: Mapped[AiScene] = mapped_column(
        Enum(AiScene, name="ai_scene", values_callable=_enum_values),
        primary_key=True,
    )
    key_source: Mapped[AiKeySource] = mapped_column(
        Enum(AiKeySource, name="ai_key_source", values_callable=_enum_values),
        primary_key=True,
    )
    call_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    fallback_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    error_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    input_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default=text("0"))
    output_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default=text("0"))
    cost_cny: Mapped[Decimal] = mapped_column(
        Numeric(14, 6),
        nullable=False,
        default=Decimal("0"),
        server_default=text("0"),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


__all__ = [
    "AiModel",
    "AiPlatformSceneRoute",
    "AiProvider",
    "AiQuotaMonth",
    "AiQuotaReservation",
    "AiRateEvent",
    "AiUsageDaily",
]
