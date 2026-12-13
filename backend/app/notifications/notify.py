"""统一系统通知发送唯一入口：事务内去重落盘、偏好过滤与提交后 SSE 提示。

铁律（#114 / #115）：
- 全仓发送系统通知一律调用本模块 notify() / notify_platform()，不得直接写 notifications / platform_notifications 表；
- 单次调用收件人上限 1000（超出抛 ValueError，大规模群发只走公告收件管线）；
- 紧急与重要级别永不因偏好跳过，仅 normal / silent 遵循 notification_preferences.in_app 偏好。

不注册为 AI 工具：系统通知发送底座仅供后端业务服务与任务中心调用。
"""

import asyncio
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final
from uuid import UUID

from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.orm import Session as SyncSession
from sqlalchemy.orm import SessionTransaction

from app.db.tenant.notification_preferences import NotificationLevel, NotificationPreference
from app.notifications.channels import (
    CHANNEL_REGISTRY,
    ChannelCode,
    DeliveryContext,
    DeliveryItem,
)
from app.notifications.links import NotificationLink
from app.notifications.sse import (
    SseNotificationChangedData,
    SseTarget,
    emit_sse_event_in_session,
    publish_event,
    publish_sse_event_via_engine,
)
from app.notifications.templates import TemplateCode, render_template

logger = logging.getLogger(__name__)

MAX_NOTIFY_RECIPIENTS: Final[int] = 1000
MAX_DEDUPE_KEY_LEN: Final[int] = 200
CONFIGURABLE_NOTIFICATION_LEVELS: Final[frozenset[NotificationLevel]] = frozenset(
    {
        NotificationLevel.NORMAL,
        NotificationLevel.SILENT,
    }
)


@dataclass(frozen=True, slots=True)
class EmployeeRecipient:
    """租户通知收件人（员工编号 + 对应平台账号编号）。"""

    employee_id: UUID
    account_id: UUID


@dataclass(frozen=True, slots=True)
class AccountRecipient:
    """平台通知收件人（平台账号编号）。"""

    account_id: UUID


@dataclass(frozen=True, slots=True)
class NotifyResult:
    """notify() / notify_platform() 执行统计。"""

    level: NotificationLevel
    created_ids: tuple[UUID, ...]
    created_account_ids: tuple[UUID, ...]
    skipped_by_preference: int
    deduplicated: int


def _validate_common_args(
    *,
    recipient_count: int,
    dedupe_key: str,
    level: NotificationLevel,
    expires_at: datetime | None,
) -> str:
    if recipient_count > MAX_NOTIFY_RECIPIENTS:
        raise ValueError(
            f"单次通知收件人不能超过 {MAX_NOTIFY_RECIPIENTS} 人（收到 {recipient_count} 人），"
            "大规模群发请走公告收件管线"
        )
    clean_dedupe = dedupe_key.strip()
    if not clean_dedupe or len(clean_dedupe) > MAX_DEDUPE_KEY_LEN:
        raise ValueError(f"通知去重键 dedupe_key 必须为 1–{MAX_DEDUPE_KEY_LEN} 个非空字符")
    if expires_at is not None and (expires_at.tzinfo is None or expires_at.utcoffset() is None):
        raise ValueError("通知到期时间 expires_at 必须包含时区信息")
    if level is NotificationLevel.BANNER and expires_at is None:
        raise ValueError("横幅级别通知必须提供 expires_at")
    return clean_dedupe


_PENDING_EVENTS: Final = "notifications.pending_by_transaction"


def _on_tenant_commit(session: SyncSession) -> None:
    tx = session.get_nested_transaction() or session.get_transaction()
    if tx is None:
        return
    pending: dict[SessionTransaction, list[Callable[[], None]]] = session.info[_PENDING_EVENTS]
    callbacks = pending.pop(tx, [])
    if tx.parent is not None:
        # 保存点释放后仍可能被外层回滚，只把待发事件交给父事务。
        pending.setdefault(tx.parent, []).extend(callbacks)
    else:
        for publish in callbacks:
            publish()


def _discard_tenant_events(session: SyncSession, tx: SessionTransaction) -> None:
    # 提交已取走事件。回滚和会话关闭也会结束事务，丢弃未移交的事件。
    session.info[_PENDING_EVENTS].pop(tx, None)


def _schedule_tenant_notification_after_commit(
    tenant_session: AsyncSession,
    *,
    platform_engine: AsyncEngine,
    tenant_id: UUID,
    account_ids: tuple[UUID, ...],
    notification_id: UUID | None,
    level: NotificationLevel,
) -> None:
    """每个会话只登记一次回调，避免遍历事件队列时改动监听器。"""
    sync_sess: SyncSession = tenant_session.sync_session
    tx = sync_sess.get_nested_transaction() or sync_sess.get_transaction()
    if tx is None:
        raise RuntimeError("通知广播必须绑定到写入通知的租户事务")
    if _PENDING_EVENTS not in sync_sess.info:
        event.listen(sync_sess, "after_commit", _on_tenant_commit)
        event.listen(sync_sess, "after_transaction_end", _discard_tenant_events)
        sync_sess.info[_PENDING_EVENTS] = {}
    loop = asyncio.get_running_loop()
    data = SseNotificationChangedData(
        reason="created",
        notification_id=notification_id,
        level=level,
    )

    def publish() -> None:
        task = loop.create_task(
            publish_sse_event_via_engine(
                platform_engine,
                target_scope="tenant",
                tenant_id=tenant_id,
                event_type="notification.changed",
                data=data,
                account_ids=account_ids,
            )
        )

        def _log_exc(done_task: asyncio.Task[None]) -> None:
            if not done_task.cancelled() and done_task.exception() is not None:
                logger.warning(
                    "提交后发送 notification.changed SSE 失败",
                    extra={"tenant_id": str(tenant_id), "error_type": type(done_task.exception()).__name__},
                )

        task.add_done_callback(_log_exc)

    sync_sess.info[_PENDING_EVENTS].setdefault(tx, []).append(publish)


async def notify(
    tenant_session: AsyncSession,
    *,
    recipients: Sequence[EmployeeRecipient],
    template: TemplateCode,
    variables: Mapping[str, str | int],
    dedupe_key: str,
    link: NotificationLink | None = None,
    expires_at: datetime | None = None,
    tenant_id: UUID | None = None,
    platform_session: AsyncSession | None = None,
    platform_engine: AsyncEngine | None = None,
    now: datetime | None = None,
) -> NotifyResult:
    """租户侧系统通知唯一发送入口：在调用方租户事务内按偏好过滤并幂等写行，提交后发 notification.changed。"""
    decl, title, body = render_template(template, variables)
    clean_dedupe = _validate_common_args(
        recipient_count=len(recipients),
        dedupe_key=dedupe_key,
        level=decl.level,
        expires_at=expires_at,
    )
    if link is not None and not isinstance(link, NotificationLink):
        raise TypeError("link 必须为已校验的 NotificationLink 实例或 None")

    # 按 employee_id 去重并保序
    unique_recipients: list[EmployeeRecipient] = []
    seen_employees: set[UUID] = set()
    for rec in recipients:
        if rec.employee_id not in seen_employees:
            seen_employees.add(rec.employee_id)
            unique_recipients.append(rec)

    if not unique_recipients:
        return NotifyResult(
            level=decl.level,
            created_ids=(),
            created_account_ids=(),
            skipped_by_preference=0,
            deduplicated=0,
        )

    # 仅 normal / silent 遵循 notification_preferences.in_app；无行 = 默认接收
    disabled_employees: set[UUID] = set()
    if decl.level in CONFIGURABLE_NOTIFICATION_LEVELS:
        emp_ids = [rec.employee_id for rec in unique_recipients]
        disabled_rows = (
            (
                await tenant_session.execute(
                    select(NotificationPreference.employee_id).where(
                        NotificationPreference.employee_id.in_(emp_ids),
                        NotificationPreference.level == decl.level.value,
                        NotificationPreference.channel == ChannelCode.IN_APP.value,
                        NotificationPreference.enabled.is_(False),
                    )
                )
            )
            .scalars()
            .all()
        )
        disabled_employees = set(disabled_rows)

    eligible = [rec for rec in unique_recipients if rec.employee_id not in disabled_employees]
    skipped_count = len(unique_recipients) - len(eligible)
    if not eligible:
        return NotifyResult(
            level=decl.level,
            created_ids=(),
            created_account_ids=(),
            skipped_by_preference=skipped_count,
            deduplicated=0,
        )

    effective_now = datetime.now(UTC) if now is None else now
    batch = [
        DeliveryItem(
            recipient_account_id=rec.account_id,
            recipient_employee_id=rec.employee_id,
            level=decl.level,
            template_code=decl.code.value,
            title=title,
            body=body,
            dedupe_key=clean_dedupe,
            link=link,
            expires_at=expires_at,
            created_at=effective_now,
        )
        for rec in eligible
    ]
    channel = CHANNEL_REGISTRY[ChannelCode.IN_APP]
    delivery = await channel.deliver(DeliveryContext(session=tenant_session, is_platform=False), batch)

    if delivery.created_ids and tenant_id is not None:
        single_id = delivery.created_ids[0] if len(delivery.created_ids) == 1 else None
        if platform_session is not None:
            await emit_sse_event_in_session(
                platform_session,
                target_scope="tenant",
                tenant_id=tenant_id,
                event_type="notification.changed",
                data=SseNotificationChangedData(
                    reason="created",
                    notification_id=single_id,
                    level=decl.level,
                ),
                account_ids=delivery.created_account_ids,
            )
        elif platform_engine is not None:
            _schedule_tenant_notification_after_commit(
                tenant_session,
                platform_engine=platform_engine,
                tenant_id=tenant_id,
                account_ids=delivery.created_account_ids,
                notification_id=single_id,
                level=decl.level,
            )

    return NotifyResult(
        level=decl.level,
        created_ids=delivery.created_ids,
        created_account_ids=delivery.created_account_ids,
        skipped_by_preference=skipped_count,
        deduplicated=delivery.deduplicated,
    )


async def notify_platform(
    platform_session: AsyncSession,
    *,
    recipients: Sequence[AccountRecipient],
    template: TemplateCode,
    variables: Mapping[str, str | int],
    dedupe_key: str,
    link: NotificationLink | None = None,
    expires_at: datetime | None = None,
    now: datetime | None = None,
) -> NotifyResult:
    """平台侧系统通知唯一发送入口：在调用方平台库事务内幂等写行并经同事务 pg_notify 在提交后发 SSE。"""
    decl, title, body = render_template(template, variables)
    clean_dedupe = _validate_common_args(
        recipient_count=len(recipients),
        dedupe_key=dedupe_key,
        level=decl.level,
        expires_at=expires_at,
    )
    if link is not None and not isinstance(link, NotificationLink):
        raise TypeError("link 必须为已校验的 NotificationLink 实例或 None")

    unique_recipients: list[AccountRecipient] = []
    seen_accounts: set[UUID] = set()
    for rec in recipients:
        if rec.account_id not in seen_accounts:
            seen_accounts.add(rec.account_id)
            unique_recipients.append(rec)

    if not unique_recipients:
        return NotifyResult(
            level=decl.level,
            created_ids=(),
            created_account_ids=(),
            skipped_by_preference=0,
            deduplicated=0,
        )

    effective_now = datetime.now(UTC) if now is None else now
    batch = [
        DeliveryItem(
            recipient_account_id=rec.account_id,
            recipient_employee_id=None,
            level=decl.level,
            template_code=decl.code.value,
            title=title,
            body=body,
            dedupe_key=clean_dedupe,
            link=link,
            expires_at=expires_at,
            created_at=effective_now,
        )
        for rec in unique_recipients
    ]
    channel = CHANNEL_REGISTRY[ChannelCode.IN_APP]
    delivery = await channel.deliver(DeliveryContext(session=platform_session, is_platform=True), batch)

    if delivery.created_ids:
        single_id = delivery.created_ids[0] if len(delivery.created_ids) == 1 else None
        await publish_event(
            platform_session,
            target=SseTarget.platform_accounts(delivery.created_account_ids),
            event_type="notification.changed",
            data=SseNotificationChangedData(
                reason="created",
                notification_id=single_id,
                level=decl.level,
            ),
        )

    return NotifyResult(
        level=decl.level,
        created_ids=delivery.created_ids,
        created_account_ids=delivery.created_account_ids,
        skipped_by_preference=0,
        deduplicated=delivery.deduplicated,
    )


__all__ = [
    "CONFIGURABLE_NOTIFICATION_LEVELS",
    "MAX_DEDUPE_KEY_LEN",
    "MAX_NOTIFY_RECIPIENTS",
    "AccountRecipient",
    "EmployeeRecipient",
    "NotifyResult",
    "notify",
    "notify_platform",
]
