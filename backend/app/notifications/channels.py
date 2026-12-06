"""通知渠道抽象协议与登记表（v1 只注册站内渠道 in_app，其余为方案预留扩展点）。

不注册为 AI 工具：通知渠道登记表属于底座基础设施，严禁开放给 AI 智能体调用。
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from types import MappingProxyType
from typing import Final, Protocol
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.tenant.notification_preferences import NotificationLevel
from app.notifications.links import NotificationLink


class ChannelCode(StrEnum):
    """通知渠道码枚举（与 notification_preferences.channel 逐字对齐）。"""

    IN_APP = "in_app"
    DINGTALK = "dingtalk"
    EMAIL = "email"
    SMS = "sms"


AVAILABLE_CHANNEL_CODES: Final[frozenset[ChannelCode]] = frozenset({ChannelCode.IN_APP})
RESERVED_CHANNEL_CODES: Final[frozenset[ChannelCode]] = frozenset(
    {
        ChannelCode.DINGTALK,
        ChannelCode.EMAIL,
        ChannelCode.SMS,
    }
)


@dataclass(frozen=True, slots=True)
class DeliveryItem:
    """单条待投递站内通知载荷。"""

    recipient_account_id: UUID
    recipient_employee_id: UUID | None
    level: NotificationLevel
    template_code: str
    title: str
    body: str
    dedupe_key: str
    link: NotificationLink | None
    expires_at: datetime | None
    created_at: datetime


@dataclass(frozen=True, slots=True)
class DeliveryContext:
    """渠道投递上下文（复用调用方数据库事务，不自行提交）。"""

    session: AsyncSession
    is_platform: bool


@dataclass(frozen=True, slots=True)
class ChannelDeliveryResult:
    """单个渠道的批量投递统计。"""

    created_ids: tuple[UUID, ...]
    created_account_ids: tuple[UUID, ...]
    deduplicated: int


class NotificationChannel(Protocol):
    """通知投递渠道统一协议（后续钉钉/邮件/短信渠道实现该协议并登记）。"""

    @property
    def code(self) -> ChannelCode: ...

    async def deliver(
        self,
        ctx: DeliveryContext,
        batch: Sequence[DeliveryItem],
    ) -> ChannelDeliveryResult: ...


class InAppNotificationChannel:
    """v1 唯一生效的站内通知渠道：在调用方事务内幂等写 notifications / platform_notifications。"""

    @property
    def code(self) -> ChannelCode:
        return ChannelCode.IN_APP

    async def deliver(
        self,
        ctx: DeliveryContext,
        batch: Sequence[DeliveryItem],
    ) -> ChannelDeliveryResult:
        if not batch:
            return ChannelDeliveryResult(created_ids=(), created_account_ids=(), deduplicated=0)

        from sqlalchemy.dialects.postgresql import insert as pg_insert

        from app.db.platform.notifications import PlatformNotification
        from app.db.tenant.notifications import Notification

        if ctx.is_platform:
            rows = [
                {
                    "recipient_account_id": item.recipient_account_id,
                    "level": item.level.value,
                    "template_code": item.template_code,
                    "title": item.title,
                    "body": item.body,
                    "link_target": item.link.target.value if item.link is not None else None,
                    "link_params": dict(item.link.params) if item.link is not None else None,
                    "dedupe_key": item.dedupe_key,
                    "created_at": item.created_at,
                    "expires_at": item.expires_at,
                }
                for item in batch
            ]
            stmt = (
                pg_insert(PlatformNotification)
                .values(rows)
                .on_conflict_do_nothing(constraint="uq_platform_notifications_recipient_dedupe")
                .returning(PlatformNotification.id, PlatformNotification.recipient_account_id)
            )
            inserted = (await ctx.session.execute(stmt)).all()
        else:
            rows = [
                {
                    "recipient_employee_id": item.recipient_employee_id,
                    "recipient_account_id": item.recipient_account_id,
                    "level": item.level.value,
                    "template_code": item.template_code,
                    "title": item.title,
                    "body": item.body,
                    "link_target": item.link.target.value if item.link is not None else None,
                    "link_params": dict(item.link.params) if item.link is not None else None,
                    "dedupe_key": item.dedupe_key,
                    "created_at": item.created_at,
                    "expires_at": item.expires_at,
                }
                for item in batch
            ]
            stmt = (
                pg_insert(Notification)
                .values(rows)
                .on_conflict_do_nothing(constraint="uq_notifications_recipient_dedupe")
                .returning(Notification.id, Notification.recipient_account_id)
            )
            inserted = (await ctx.session.execute(stmt)).all()

        created_ids = tuple(row[0] for row in inserted)
        created_accounts = tuple(dict.fromkeys(row[1] for row in inserted))
        deduplicated = len(batch) - len(created_ids)
        return ChannelDeliveryResult(
            created_ids=created_ids,
            created_account_ids=created_accounts,
            deduplicated=deduplicated,
        )


_IN_APP_CHANNEL: Final[InAppNotificationChannel] = InAppNotificationChannel()

# v1 渠道登记表：仅注册站内渠道 in_app；dingtalk/email/sms 保留为渠道码，不在登记表
CHANNEL_REGISTRY: Final[Mapping[ChannelCode, NotificationChannel]] = MappingProxyType(
    {
        ChannelCode.IN_APP: _IN_APP_CHANNEL,
    }
)


def get_registered_channel(code: ChannelCode) -> NotificationChannel:
    channel = CHANNEL_REGISTRY.get(code)
    if channel is None:
        raise ValueError(f"通知渠道 {code.value} 尚未开放")
    return channel


__all__ = [
    "AVAILABLE_CHANNEL_CODES",
    "CHANNEL_REGISTRY",
    "RESERVED_CHANNEL_CODES",
    "ChannelCode",
    "ChannelDeliveryResult",
    "DeliveryContext",
    "DeliveryItem",
    "InAppNotificationChannel",
    "NotificationChannel",
    "get_registered_channel",
]
