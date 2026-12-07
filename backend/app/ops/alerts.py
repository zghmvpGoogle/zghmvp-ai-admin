"""平台运维告警状态机与通知去重（S7A / #129 / #130）。

规则：
- 新问题：插入 ops_alerts 活跃行，经 notify_platform() 通知全部可用平台管理员（critical→important，warning→normal），
  写入平台审计 ops.alert_opened，并按 ERROR / WARNING 级别写结构化日志（进入 GlitchTip）；
- 持续未恢复：更新 last_seen_at；若告警升级或距上次通知满 6 小时则再提醒一次；
- 已恢复：写 resolved_at，发 normal 级别恢复通知，写入平台审计 ops.alert_resolved。
"""

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.permissions import list_available_platform_admin_account_ids
from app.db.platform.audit import AuditAction, AuditActorType, AuditOutcome, record_platform_audit
from app.db.platform.ops import OpsAlert, OpsAlertSeverity
from app.notifications.notify import AccountRecipient, notify_platform
from app.notifications.templates import TemplateCode
from app.ops.health import AlertSignal

logger = logging.getLogger(__name__)

ALERT_REMINDER_INTERVAL: Final[timedelta] = timedelta(hours=6)


@dataclass(frozen=True, slots=True)
class AlertSweepResult:
    """单次告警状态机对账结果统计。"""

    opened_keys: tuple[str, ...]
    reminded_keys: tuple[str, ...]
    resolved_keys: tuple[str, ...]
    active_count: int


async def list_open_alerts(platform_session: AsyncSession) -> list[OpsAlert]:
    """查询当前全部未恢复告警（按首次发现时间倒序）。"""
    return list(
        (
            await platform_session.execute(
                select(OpsAlert)
                .where(OpsAlert.resolved_at.is_(None))
                .order_by(OpsAlert.first_seen_at.desc(), OpsAlert.alert_key.asc())
            )
        )
        .scalars()
        .all()
    )


def _template_for_severity(severity: OpsAlertSeverity) -> TemplateCode:
    if severity is OpsAlertSeverity.CRITICAL:
        return TemplateCode.OPS_ALERT_CRITICAL
    return TemplateCode.OPS_ALERT_WARNING


def _log_alert_event(*, signal: AlertSignal, phase: str) -> None:
    extra = {
        "alert_key": signal.alert_key,
        "category": signal.category,
        "severity": signal.severity.value,
        "phase": phase,
    }
    if signal.severity is OpsAlertSeverity.CRITICAL:
        logger.error("平台运维严重告警：%s（%s）", signal.title, signal.summary, extra=extra)
    else:
        logger.warning("平台运维告警提醒：%s（%s）", signal.title, signal.summary, extra=extra)


async def reconcile_ops_alerts(
    platform_session: AsyncSession,
    signals: Sequence[AlertSignal],
    *,
    now: datetime | None = None,
) -> AlertSweepResult:
    """在调用方平台库事务内对账当前告警信号与 ops_alerts 活跃行并投递站内通知与审计。"""
    current = datetime.now(UTC) if now is None else now
    signal_by_key: dict[str, AlertSignal] = {}
    for sig in signals:
        existing_sig = signal_by_key.get(sig.alert_key)
        if existing_sig is None or (
            existing_sig.severity is OpsAlertSeverity.WARNING and sig.severity is OpsAlertSeverity.CRITICAL
        ):
            signal_by_key[sig.alert_key] = sig

    open_rows = list(
        (
            await platform_session.execute(
                select(OpsAlert).where(OpsAlert.resolved_at.is_(None)).order_by(OpsAlert.id.asc()).with_for_update()
            )
        )
        .scalars()
        .all()
    )
    open_by_key = {row.alert_key: row for row in open_rows}

    admin_ids = await list_available_platform_admin_account_ids(platform_session)
    recipients = tuple(AccountRecipient(account_id=aid) for aid in admin_ids)

    opened_keys: list[str] = []
    reminded_keys: list[str] = []
    resolved_keys: list[str] = []

    # 1. 新触发或持续中的告警
    for alert_key in sorted(signal_by_key):
        signal = signal_by_key[alert_key]
        existing = open_by_key.get(alert_key)
        if existing is None:
            row = OpsAlert(
                alert_key=signal.alert_key,
                category=signal.category,
                severity=signal.severity.value,
                title=signal.title[:200],
                detail=dict(signal.detail),
                first_seen_at=current,
                last_seen_at=current,
                last_notified_at=current,
                resolved_at=None,
            )
            platform_session.add(row)
            await platform_session.flush()

            notify_result = await notify_platform(
                platform_session,
                recipients=recipients,
                template=_template_for_severity(signal.severity),
                variables={
                    "alert_title": signal.title[:150],
                    "alert_summary": signal.summary[:1000],
                },
                dedupe_key=f"ops:alert:{row.id}:open",
                now=current,
            )
            await record_platform_audit(
                platform_session,
                actor_type=AuditActorType.SYSTEM,
                actor_description="运维健康巡检",
                action=AuditAction.OPS_ALERT_OPENED,
                target_type="ops_alert",
                target_id=row.id,
                outcome=AuditOutcome.ALLOWED,
                detail={
                    "alert_key": signal.alert_key,
                    "category": signal.category,
                    "severity": signal.severity.value,
                    "title": row.title,
                    "notified_admin_count": len(notify_result.created_account_ids),
                },
            )
            _log_alert_event(signal=signal, phase="opened")
            opened_keys.append(alert_key)
            continue

        escalated = existing.severity == OpsAlertSeverity.WARNING.value and signal.severity is OpsAlertSeverity.CRITICAL
        due_reminder = (
            existing.last_notified_at is None or (current - existing.last_notified_at) >= ALERT_REMINDER_INTERVAL
        )
        existing.last_seen_at = current
        existing.severity = signal.severity.value
        existing.title = signal.title[:200]
        existing.detail = dict(signal.detail)

        if escalated or due_reminder:
            reminder_bucket = int(current.timestamp())
            await notify_platform(
                platform_session,
                recipients=recipients,
                template=_template_for_severity(signal.severity),
                variables={
                    "alert_title": signal.title[:150],
                    "alert_summary": signal.summary[:1000],
                },
                dedupe_key=f"ops:alert:{existing.id}:remind:{reminder_bucket}",
                now=current,
            )
            existing.last_notified_at = current
            _log_alert_event(signal=signal, phase="escalated" if escalated else "reminded")
            reminded_keys.append(alert_key)

    # 2. 已恢复的告警
    for alert_key in sorted(open_by_key):
        if alert_key in signal_by_key:
            continue
        row = open_by_key[alert_key]
        row.resolved_at = current
        row.last_seen_at = current
        duration_seconds = max(0, int((current - row.first_seen_at).total_seconds()))
        notify_result = await notify_platform(
            platform_session,
            recipients=recipients,
            template=TemplateCode.OPS_ALERT_RESOLVED,
            variables={
                "alert_title": row.title[:150],
                "alert_summary": f"告警项 {row.alert_key} 已恢复正常（持续 {duration_seconds} 秒）",
            },
            dedupe_key=f"ops:alert:{row.id}:resolved",
            now=current,
        )
        await record_platform_audit(
            platform_session,
            actor_type=AuditActorType.SYSTEM,
            actor_description="运维健康巡检",
            action=AuditAction.OPS_ALERT_RESOLVED,
            target_type="ops_alert",
            target_id=row.id,
            outcome=AuditOutcome.ALLOWED,
            detail={
                "alert_key": row.alert_key,
                "category": row.category,
                "severity": row.severity,
                "title": row.title,
                "notified_admin_count": len(notify_result.created_account_ids),
                "duration_seconds": duration_seconds,
            },
        )
        logger.info(
            "平台运维告警已恢复：%s",
            row.title,
            extra={
                "alert_key": row.alert_key,
                "category": row.category,
                "severity": row.severity,
                "phase": "resolved",
                "duration_seconds": duration_seconds,
            },
        )
        resolved_keys.append(alert_key)

    await platform_session.flush()
    return AlertSweepResult(
        opened_keys=tuple(opened_keys),
        reminded_keys=tuple(reminded_keys),
        resolved_keys=tuple(resolved_keys),
        active_count=len(signal_by_key),
    )


__all__ = [
    "ALERT_REMINDER_INTERVAL",
    "AlertSweepResult",
    "list_open_alerts",
    "reconcile_ops_alerts",
]
