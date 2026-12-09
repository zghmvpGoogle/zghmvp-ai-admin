"""AI 租户月度 Token 额度原子预留/结算/释放与单用户 60 秒滑窗限流（ADR 0010 / #121 / #122）。

不注册为 AI 工具：额度与限流属于网关风控底座，严禁开放给 AI 智能体调用。
"""

import hashlib
import math
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import MappingProxyType
from typing import Final
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from pydantic_ai.messages import ModelMessage
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.egress import count_message_chars
from app.core.errors import AppError, ErrorCode
from app.db.ai_enums import AiQuotaReservationStatus, AiScene
from app.db.platform.ai import AiQuotaMonth, AiQuotaReservation, AiRateEvent

SHANGHAI_TZ: Final[ZoneInfo] = ZoneInfo("Asia/Shanghai")

# 各场景单次模型输出 Token 上限（代码常量，同时作为 max_tokens 传给模型）
SCENE_MAX_OUTPUT_TOKENS: Final[MappingProxyType[AiScene, int]] = MappingProxyType(
    {
        AiScene.ASSISTANT_CHAT: 2048,
        AiScene.LIST_FILTER: 1024,
        AiScene.FORM_FILL: 1024,
        AiScene.RECORD_SUMMARY: 2048,
        AiScene.ANNOUNCEMENT_DRAFT: 4096,
        AiScene.ASSESSMENT_EXTRACT: 4096,
    }
)

RATE_WINDOW_SECONDS: Final[int] = 60
STALE_RESERVATION_MINUTES: Final[int] = 10
RATE_EVENT_RETENTION_MINUTES: Final[int] = 60
CONNECTION_TEST_RATE_LIMIT_PER_MINUTE: Final[int] = 5


def shanghai_now_date(now: datetime | None = None) -> date:
    """将 UTC 时间转换为 Asia/Shanghai 自然日。"""
    ts = datetime.now(UTC) if now is None else now.astimezone(UTC)
    return ts.astimezone(SHANGHAI_TZ).date()


def shanghai_month_start(now: datetime | None = None) -> date:
    """将 UTC 时间转换为 Asia/Shanghai 自然月首日（YYYY-MM-01）。"""
    d = shanghai_now_date(now)
    return date(d.year, d.month, 1)


def parse_usage_month(raw_month: str | None, *, now: datetime | None = None) -> date:
    """解析 YYYY-MM 月份字符串为自然月首日；缺省返回当前 Asia/Shanghai 自然月首日。"""
    if raw_month is None or not raw_month.strip():
        return shanghai_month_start(now)
    cleaned = raw_month.strip()
    parts = cleaned.split("-")
    if len(parts) != 2 or len(parts[0]) != 4 or len(parts[1]) != 2 or not (parts[0].isdigit() and parts[1].isdigit()):
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "月份格式必须为 YYYY-MM",
            detail={
                "fields": [{"loc": ["query", "month"], "code": "invalid_month", "message": "月份格式必须为 YYYY-MM"}]
            },
        )
    year, month = int(parts[0]), int(parts[1])
    if not (2000 <= year <= 2100 and 1 <= month <= 12):
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "月份超出有效范围",
            detail={"fields": [{"loc": ["query", "month"], "code": "invalid_month", "message": "月份超出有效范围"}]},
        )
    return date(year, month, 1)


def estimate_request_tokens(scene: AiScene, filtered_messages: Sequence[ModelMessage]) -> int:
    """预估单次模型请求 Token：经过滤后字符数 ÷ 2（向上取整）+ 场景输出上限。"""
    char_count = count_message_chars(filtered_messages)
    input_est = math.ceil(char_count / 2)
    return input_est + SCENE_MAX_OUTPUT_TOKENS[scene]


def _advisory_lock_key(namespace: str, *parts: object) -> int:
    digest = hashlib.sha256(":".join((namespace, *(str(p) for p in parts))).encode("utf-8")).digest()
    return int.from_bytes(digest[:8], byteorder="big", signed=True)


async def check_and_record_user_rate_limit(
    platform_session: AsyncSession,
    *,
    tenant_id: UUID,
    account_id: UUID,
    limit_per_minute: int,
    now: datetime | None = None,
) -> None:
    """租户 + 账号事务级咨询锁 60 秒滑窗限流（超限抛 RATE_LIMITED 并附 detail.retry_after_seconds）。"""
    effective_now = datetime.now(UTC) if now is None else now.astimezone(UTC)
    window_start = effective_now - timedelta(seconds=RATE_WINDOW_SECONDS)

    lock_key = _advisory_lock_key("ai_user_rate", tenant_id, account_id)
    await platform_session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock_key})

    row = (
        await platform_session.execute(
            select(func.count(AiRateEvent.id), func.min(AiRateEvent.created_at)).where(
                AiRateEvent.tenant_id == tenant_id,
                AiRateEvent.account_id == account_id,
                AiRateEvent.created_at > window_start,
            )
        )
    ).one()
    recent_count = int(row[0] or 0)
    oldest_at: datetime | None = row[1]

    if recent_count >= limit_per_minute:
        if oldest_at is not None:
            elapsed_until_reset = (oldest_at + timedelta(seconds=RATE_WINDOW_SECONDS) - effective_now).total_seconds()
            retry_seconds = max(1, min(RATE_WINDOW_SECONDS, math.ceil(elapsed_until_reset)))
        else:
            retry_seconds = RATE_WINDOW_SECONDS
        raise AppError(
            ErrorCode.RATE_LIMITED,
            f"AI 请求过于频繁，请 {retry_seconds} 秒后重试",
            detail={"retry_after_seconds": retry_seconds},
        )

    platform_session.add(
        AiRateEvent(
            tenant_id=tenant_id,
            account_id=account_id,
            created_at=effective_now,
        )
    )
    await platform_session.flush()


async def reserve_platform_quota(
    platform_session: AsyncSession,
    *,
    tenant_id: UUID,
    account_id: UUID,
    run_id: UUID,
    scene: AiScene,
    estimated_tokens: int,
    monthly_quota: int,
    now: datetime | None = None,
) -> UUID:
    """单条条件 UPDATE 并发原子预留平台月度 Token 额度（失败抛 PLAN_LIMIT_EXCEEDED）。"""
    effective_now = datetime.now(UTC) if now is None else now.astimezone(UTC)
    month_start = shanghai_month_start(effective_now)
    est = max(0, int(estimated_tokens))
    quota_limit = max(0, int(monthly_quota))

    if quota_limit <= 0 or est > quota_limit:
        used_now = await platform_session.scalar(
            select(AiQuotaMonth.used_tokens).where(
                AiQuotaMonth.tenant_id == tenant_id,
                AiQuotaMonth.month == month_start,
            )
        )
        raise AppError(
            ErrorCode.PLAN_LIMIT_EXCEEDED,
            "本月平台 AI 额度不足，请联系管理员调整套餐或配置租户自有密钥",
            detail={
                "quota": "ai_monthly_tokens",
                "limit": quota_limit,
                "used": int(used_now or 0),
            },
        )

    # 先幂等确保自然月台账行存在
    await platform_session.execute(
        pg_insert(AiQuotaMonth)
        .values(
            tenant_id=tenant_id,
            month=month_start,
            reserved_tokens=0,
            used_tokens=0,
            used_cost_cny=Decimal("0"),
            call_count=0,
            fallback_count=0,
            updated_at=effective_now,
        )
        .on_conflict_do_nothing(index_elements=["tenant_id", "month"])
    )

    # 单条原子条件更新：保证高并发下 used + reserved + est 绝不超过月度上限
    updated_row = (
        await platform_session.execute(
            update(AiQuotaMonth)
            .where(
                AiQuotaMonth.tenant_id == tenant_id,
                AiQuotaMonth.month == month_start,
                (AiQuotaMonth.used_tokens + AiQuotaMonth.reserved_tokens + est) <= quota_limit,
            )
            .values(
                reserved_tokens=AiQuotaMonth.reserved_tokens + est,
                updated_at=effective_now,
            )
            .returning(AiQuotaMonth.used_tokens, AiQuotaMonth.reserved_tokens)
        )
    ).one_or_none()

    if updated_row is None:
        current_used = int(
            (
                await platform_session.scalar(
                    select(AiQuotaMonth.used_tokens).where(
                        AiQuotaMonth.tenant_id == tenant_id,
                        AiQuotaMonth.month == month_start,
                    )
                )
            )
            or 0
        )
        raise AppError(
            ErrorCode.PLAN_LIMIT_EXCEEDED,
            "本月平台 AI 额度已用尽，请联系管理员调整套餐或配置租户自有密钥",
            detail={
                "quota": "ai_monthly_tokens",
                "limit": quota_limit,
                "used": current_used,
            },
        )

    reservation_id = uuid4()
    platform_session.add(
        AiQuotaReservation(
            id=reservation_id,
            tenant_id=tenant_id,
            month=month_start,
            account_id=account_id,
            run_id=run_id,
            scene=scene,
            estimated_tokens=est,
            status=AiQuotaReservationStatus.RESERVED,
            actual_tokens=None,
            created_at=effective_now,
            finished_at=None,
        )
    )
    await platform_session.flush()
    return reservation_id


async def settle_platform_quota(
    platform_session: AsyncSession,
    *,
    reservation_id: UUID,
    actual_tokens: int,
    cost_cny: Decimal,
    call_count: int = 1,
    fallback_count: int = 0,
    now: datetime | None = None,
) -> bool:
    """按实际用量结算预留（单向前进 reserved -> settled；重复调用幂等返回 False）。"""
    effective_now = datetime.now(UTC) if now is None else now.astimezone(UTC)
    actual = max(0, int(actual_tokens))
    safe_cost = max(Decimal("0"), cost_cny)
    row = (
        await platform_session.execute(
            update(AiQuotaReservation)
            .where(
                AiQuotaReservation.id == reservation_id,
                AiQuotaReservation.status == AiQuotaReservationStatus.RESERVED,
            )
            .values(
                status=AiQuotaReservationStatus.SETTLED,
                actual_tokens=actual,
                finished_at=effective_now,
            )
            .returning(
                AiQuotaReservation.tenant_id,
                AiQuotaReservation.month,
                AiQuotaReservation.estimated_tokens,
            )
        )
    ).one_or_none()
    if row is None:
        return False

    tenant_id, month_start, est = row
    await platform_session.execute(
        update(AiQuotaMonth)
        .where(AiQuotaMonth.tenant_id == tenant_id, AiQuotaMonth.month == month_start)
        .values(
            reserved_tokens=func.greatest(0, AiQuotaMonth.reserved_tokens - est),
            used_tokens=AiQuotaMonth.used_tokens + actual,
            used_cost_cny=AiQuotaMonth.used_cost_cny + safe_cost,
            call_count=AiQuotaMonth.call_count + max(0, call_count),
            fallback_count=AiQuotaMonth.fallback_count + max(0, fallback_count),
            updated_at=effective_now,
        )
    )
    await platform_session.flush()
    return True


async def release_platform_quota(
    platform_session: AsyncSession,
    *,
    reservation_id: UUID,
    actual_tokens: int = 0,
    cost_cny: Decimal = Decimal("0"),
    call_count: int = 0,
    fallback_count: int = 0,
    now: datetime | None = None,
) -> bool:
    """失败或取消时释放预留（若已产生部分用量仍按实际计入 used_tokens；幂等）。"""
    effective_now = datetime.now(UTC) if now is None else now.astimezone(UTC)
    actual = max(0, int(actual_tokens))
    safe_cost = max(Decimal("0"), cost_cny)
    row = (
        await platform_session.execute(
            update(AiQuotaReservation)
            .where(
                AiQuotaReservation.id == reservation_id,
                AiQuotaReservation.status == AiQuotaReservationStatus.RESERVED,
            )
            .values(
                status=AiQuotaReservationStatus.RELEASED,
                actual_tokens=actual,
                finished_at=effective_now,
            )
            .returning(
                AiQuotaReservation.tenant_id,
                AiQuotaReservation.month,
                AiQuotaReservation.estimated_tokens,
            )
        )
    ).one_or_none()
    if row is None:
        return False

    tenant_id, month_start, est = row
    await platform_session.execute(
        update(AiQuotaMonth)
        .where(AiQuotaMonth.tenant_id == tenant_id, AiQuotaMonth.month == month_start)
        .values(
            reserved_tokens=func.greatest(0, AiQuotaMonth.reserved_tokens - est),
            used_tokens=AiQuotaMonth.used_tokens + actual,
            used_cost_cny=AiQuotaMonth.used_cost_cny + safe_cost,
            call_count=AiQuotaMonth.call_count + max(0, call_count),
            fallback_count=AiQuotaMonth.fallback_count + max(0, fallback_count),
            updated_at=effective_now,
        )
    )
    await platform_session.flush()
    return True


async def release_stale_reservations(
    platform_session: AsyncSession,
    *,
    now: datetime | None = None,
    stale_minutes: int = STALE_RESERVATION_MINUTES,
    rate_retention_minutes: int = RATE_EVENT_RETENTION_MINUTES,
) -> tuple[int, int]:
    """释放创建超过 stale_minutes 仍处于 reserved 的孤立预留，并清理过期单用户限流事件。"""
    effective_now = datetime.now(UTC) if now is None else now.astimezone(UTC)
    stale_cutoff = effective_now - timedelta(minutes=stale_minutes)
    rate_cutoff = effective_now - timedelta(minutes=rate_retention_minutes)

    released_rows = (
        await platform_session.execute(
            update(AiQuotaReservation)
            .where(
                AiQuotaReservation.status == AiQuotaReservationStatus.RESERVED,
                AiQuotaReservation.created_at < stale_cutoff,
            )
            .values(
                status=AiQuotaReservationStatus.RELEASED,
                actual_tokens=0,
                finished_at=effective_now,
            )
            .returning(
                AiQuotaReservation.tenant_id,
                AiQuotaReservation.month,
                AiQuotaReservation.estimated_tokens,
            )
        )
    ).all()

    refund_by_bucket: dict[tuple[UUID, date], int] = {}
    for tid, m, est in released_rows:
        key = (tid, m)
        refund_by_bucket[key] = refund_by_bucket.get(key, 0) + int(est)

    for (tid, m), total_est in refund_by_bucket.items():
        await platform_session.execute(
            update(AiQuotaMonth)
            .where(AiQuotaMonth.tenant_id == tid, AiQuotaMonth.month == m)
            .values(
                reserved_tokens=func.greatest(0, AiQuotaMonth.reserved_tokens - total_est),
                updated_at=effective_now,
            )
        )

    deleted_rate = await platform_session.execute(delete(AiRateEvent).where(AiRateEvent.created_at < rate_cutoff))
    await platform_session.flush()
    return len(released_rows), int(getattr(deleted_rate, "rowcount", 0) or 0)


__all__ = [
    "CONNECTION_TEST_RATE_LIMIT_PER_MINUTE",
    "RATE_EVENT_RETENTION_MINUTES",
    "RATE_WINDOW_SECONDS",
    "SCENE_MAX_OUTPUT_TOKENS",
    "SHANGHAI_TZ",
    "STALE_RESERVATION_MINUTES",
    "check_and_record_user_rate_limit",
    "estimate_request_tokens",
    "parse_usage_month",
    "release_platform_quota",
    "release_stale_reservations",
    "reserve_platform_quota",
    "settle_platform_quota",
    "shanghai_month_start",
    "shanghai_now_date",
]
