"""消息中心与通知偏好 Pydantic 契约模型（S5B-P1 / #114 / #115）。"""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.db.tenant.notification_preferences import NotificationLevel
from app.notifications.links import NotificationLink

type NotificationListStatus = Literal["unread", "all"]


class NotificationItem(BaseModel):
    """单条站内通知视图（租户与平台共用统一结构）。"""

    id: UUID = Field(description="通知编号")
    level: NotificationLevel = Field(description="提醒级别：urgent / important / banner / normal / silent")
    template_code: str = Field(description="通知模板代码")
    title: str = Field(description="渲染后纯文本标题")
    body: str = Field(description="渲染后纯文本正文")
    link: NotificationLink | None = Field(default=None, description="已登记跳转目标（无跳转时为 null）")
    created_at: datetime = Field(description="创建时间（UTC）")
    read_at: datetime | None = Field(default=None, description="已读时间（未读为 null）")
    acknowledged_at: datetime | None = Field(default=None, description="紧急通知确认时间（未确认为 null）")
    dismissed_at: datetime | None = Field(default=None, description="横幅收起时间（未收起为 null）")
    expires_at: datetime | None = Field(default=None, description="到期时间（无到期限制为 null）")


class MyNotificationListResponse(BaseModel):
    """我的通知分页列表响应。"""

    items: list[NotificationItem]
    total: int = Field(ge=0)
    page: int = Field(ge=1)
    page_size: int = Field(ge=1)


class NotificationSummaryResponse(BaseModel):
    """通知摘要响应（登录 / 刷新 / SSE 重连补拉使用）。"""

    unread_count: int = Field(ge=0, description="未读通知总数")
    urgent_pending: list[NotificationItem] = Field(description="尚未确认的紧急通知列表")
    important_unread: list[NotificationItem] = Field(description="尚未已读的重要通知列表")
    active_banners: list[NotificationItem] = Field(description="生效中且未收起的横幅通知列表")


class MarkNotificationsReadRequest(BaseModel):
    """批量标记通知已读请求（二选一：传 ids 列表或 all=true）。"""

    model_config = ConfigDict(extra="forbid")

    ids: list[UUID] | None = Field(default=None, max_length=200, description="要标记已读的通知编号列表")
    all: bool = Field(default=False, description="是否将当前工作区全部未读通知标为已读")

    @model_validator(mode="after")
    def _validate_mode(self) -> MarkNotificationsReadRequest:
        if self.all:
            if self.ids:
                raise ValueError("all=true 时不得同时传入 ids")
            return self
        if not self.ids:
            raise ValueError("必须指定 all=true 或提供至少一条通知编号")
        return self


class MarkNotificationsReadResponse(BaseModel):
    """批量标记已读结果。"""

    updated_count: int = Field(ge=0, description="本次实际从未读变为已读的条数")
    read_at: datetime = Field(description="服务端记录的已读时间（UTC）")


class AcknowledgeNotificationResponse(BaseModel):
    """确认紧急通知响应（重复确认返回原确认时间）。"""

    notification_id: UUID = Field(description="通知编号")
    acknowledged_at: datetime = Field(description="服务端记录的确认时间（UTC）")


class DismissNotificationBannerResponse(BaseModel):
    """收起横幅通知响应（重复收起返回原收起时间）。"""

    notification_id: UUID = Field(description="通知编号")
    dismissed_at: datetime = Field(description="服务端记录的收起时间（UTC）")


class NotificationPreferenceItem(BaseModel):
    """单条通知偏好项（v1 仅开放 normal / silent × in_app）。"""

    level: str = Field(description="提醒级别（normal / silent）")
    channel: str = Field(description="通知渠道（v1 仅 in_app）")
    enabled: bool = Field(description="是否接收该级别该渠道通知")


class NotificationPreferencesResponse(BaseModel):
    """当前租户通知偏好响应。"""

    items: list[NotificationPreferenceItem]


class UpdateNotificationPreferencesRequest(BaseModel):
    """更新当前租户通知偏好请求。"""

    model_config = ConfigDict(extra="forbid")

    items: list[NotificationPreferenceItem] = Field(min_length=1, max_length=20, description="待更新的通知偏好列表")


__all__ = [
    "AcknowledgeNotificationResponse",
    "DismissNotificationBannerResponse",
    "MarkNotificationsReadRequest",
    "MarkNotificationsReadResponse",
    "MyNotificationListResponse",
    "NotificationItem",
    "NotificationLevel",
    "NotificationListStatus",
    "NotificationPreferenceItem",
    "NotificationPreferencesResponse",
    "NotificationSummaryResponse",
    "UpdateNotificationPreferencesRequest",
]
