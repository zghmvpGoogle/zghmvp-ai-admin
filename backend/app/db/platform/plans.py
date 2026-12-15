"""功能套餐 ORM 模型（平台库）：划定租户可用功能权限码与基础/分析资源上限（含 Q55 分析商业配额）。"""

from datetime import datetime
from enum import StrEnum
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    Enum,
    Integer,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.mutable import MutableList
from sqlalchemy.orm import Mapped, mapped_column

from app.db.platform.base import PlatformBase

DEFAULT_MAX_USERS = 200
DEFAULT_STORAGE_QUOTA_GB = 10
DEFAULT_MAX_CONCURRENT_TASKS = 5
DEFAULT_AI_MONTHLY_TOKEN_QUOTA = 5_000_000
DEFAULT_AI_REQUESTS_PER_USER_PER_MINUTE = 10
DEFAULT_MAX_ANALYSIS_PROJECTS = 50
DEFAULT_MAX_ANALYSIS_CONCURRENT_RUNS = 6
DEFAULT_MAX_ANALYSIS_SCHEDULES = 20
DEFAULT_MAX_ANALYSIS_SHARE_LINKS = 20
DEFAULT_ANALYSIS_HISTORY_RETENTION_DAYS = 90


class PlanStatus(StrEnum):
    """功能套餐状态：停用仅阻止新开通或切换选择，不影响已绑定租户。"""

    ENABLED = "enabled"
    DISABLED = "disabled"


def _enum_values(enum_cls: type[StrEnum]) -> list[str]:
    return [member.value for member in enum_cls]


class Plan(PlatformBase):
    """功能套餐：编码唯一不可改，含 5 项资源配额范围约束与乐观锁版本号。"""

    __tablename__ = "plans"
    __table_args__ = (
        UniqueConstraint("code"),
        CheckConstraint("code ~ '^[a-z][a-z0-9_]{1,31}$'", name="code_format"),
        CheckConstraint("btrim(name) <> ''", name="name_not_blank"),
        CheckConstraint("jsonb_typeof(permission_codes) = 'array'", name="permission_codes_is_array"),
        CheckConstraint("max_users >= 1 AND max_users <= 100000", name="max_users_range"),
        CheckConstraint("storage_quota_gb >= 1 AND storage_quota_gb <= 10240", name="storage_quota_gb_range"),
        CheckConstraint("max_concurrent_tasks >= 1 AND max_concurrent_tasks <= 50", name="max_concurrent_tasks_range"),
        CheckConstraint(
            "ai_monthly_token_quota >= 0 AND ai_monthly_token_quota <= 10000000000",
            name="ai_monthly_token_quota_range",
        ),
        CheckConstraint(
            "ai_requests_per_user_per_minute >= 1 AND ai_requests_per_user_per_minute <= 600",
            name="ai_requests_per_user_per_minute_range",
        ),
        CheckConstraint(
            "max_analysis_projects >= 1 AND max_analysis_projects <= 10000",
            name="max_analysis_projects_range",
        ),
        CheckConstraint(
            "max_analysis_concurrent_runs >= 1 AND max_analysis_concurrent_runs <= 100",
            name="max_analysis_concurrent_runs_range",
        ),
        CheckConstraint(
            "max_analysis_schedules >= 0 AND max_analysis_schedules <= 1000",
            name="max_analysis_schedules_range",
        ),
        CheckConstraint(
            "max_analysis_share_links >= 0 AND max_analysis_share_links <= 1000",
            name="max_analysis_share_links_range",
        ),
        CheckConstraint(
            "analysis_history_retention_days >= 7 AND analysis_history_retention_days <= 3650",
            name="analysis_history_retention_days_range",
        ),
        CheckConstraint("version >= 1", name="version_positive"),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        default=uuid4,
        server_default=text("gen_random_uuid()"),
    )
    code: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[PlanStatus] = mapped_column(
        Enum(
            PlanStatus,
            name="plan_status",
            values_callable=_enum_values,
        ),
        nullable=False,
        default=PlanStatus.ENABLED,
        server_default=text("'enabled'"),
    )
    permission_codes: Mapped[list[str]] = mapped_column(
        MutableList.as_mutable(JSONB),
        nullable=False,
        default=list,
        server_default=text("'[]'::jsonb"),
    )
    max_users: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=DEFAULT_MAX_USERS,
        server_default=text(str(DEFAULT_MAX_USERS)),
    )
    storage_quota_gb: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=DEFAULT_STORAGE_QUOTA_GB,
        server_default=text(str(DEFAULT_STORAGE_QUOTA_GB)),
    )
    max_concurrent_tasks: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=DEFAULT_MAX_CONCURRENT_TASKS,
        server_default=text(str(DEFAULT_MAX_CONCURRENT_TASKS)),
    )
    ai_monthly_token_quota: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        default=DEFAULT_AI_MONTHLY_TOKEN_QUOTA,
        server_default=text(str(DEFAULT_AI_MONTHLY_TOKEN_QUOTA)),
    )
    ai_requests_per_user_per_minute: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=DEFAULT_AI_REQUESTS_PER_USER_PER_MINUTE,
        server_default=text(str(DEFAULT_AI_REQUESTS_PER_USER_PER_MINUTE)),
    )
    max_analysis_projects: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=DEFAULT_MAX_ANALYSIS_PROJECTS,
        server_default=text(str(DEFAULT_MAX_ANALYSIS_PROJECTS)),
    )
    max_analysis_concurrent_runs: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=DEFAULT_MAX_ANALYSIS_CONCURRENT_RUNS,
        server_default=text(str(DEFAULT_MAX_ANALYSIS_CONCURRENT_RUNS)),
    )
    max_analysis_schedules: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=DEFAULT_MAX_ANALYSIS_SCHEDULES,
        server_default=text(str(DEFAULT_MAX_ANALYSIS_SCHEDULES)),
    )
    max_analysis_share_links: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=DEFAULT_MAX_ANALYSIS_SHARE_LINKS,
        server_default=text(str(DEFAULT_MAX_ANALYSIS_SHARE_LINKS)),
    )
    analysis_history_retention_days: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=DEFAULT_ANALYSIS_HISTORY_RETENTION_DAYS,
        server_default=text(str(DEFAULT_ANALYSIS_HISTORY_RETENTION_DAYS)),
    )
    version: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1,
        server_default=text("1"),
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
