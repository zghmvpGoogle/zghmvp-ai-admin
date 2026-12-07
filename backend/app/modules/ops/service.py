"""平台运维健康检查服务、周期巡检与每日备份服务入口（S7A / #129 / #130 / #131）。

不注册为 AI 工具：运维监控、告警巡检与物理备份属于高敏感平台基础设施操作，严禁开放给 AI 智能体。
"""

import shutil
from datetime import datetime
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.settings import Settings
from app.db.platform.audit import AuditActorType
from app.modules.ops.maintenance import DailyBackupResult, run_daily_backup
from app.modules.ops.schemas import (
    HealthStatusLiteral,
    OpsAlertSeverityLiteral,
    OpsHealthComponentRead,
    OpsMetricScalar,
    OpsOpenAlertRead,
    PlatformOpsHealthRead,
)
from app.ops.alerts import AlertSweepResult, list_open_alerts, reconcile_ops_alerts
from app.ops.health import DiskUsageFn, HealthReport, run_health_checks
from app.tenancy.routing import TenantEnginePool


def _narrow_health_status(value: str) -> HealthStatusLiteral:
    if value == "critical":
        return "critical"
    if value == "warning":
        return "warning"
    return "ok"


def _narrow_alert_severity(value: str) -> OpsAlertSeverityLiteral:
    return "critical" if value == "critical" else "warning"


def _narrow_scalar_dict(raw: dict[str, object]) -> dict[str, OpsMetricScalar]:
    result: dict[str, OpsMetricScalar] = {}
    for k, v in raw.items():
        if v is None or isinstance(v, str | int | float | bool):
            result[k] = v
        else:
            result[k] = str(v)
    return result


async def get_platform_ops_health(
    platform_session: AsyncSession,
    *,
    settings: Settings,
    engine_pool: TenantEnginePool | None = None,
    disk_usage_fn: DiskUsageFn = shutil.disk_usage,
    now: datetime | None = None,
) -> PlatformOpsHealthRead:
    """实时汇总平台 11 项健康检查结果与当前未恢复告警清单（只读，不修改告警状态）。"""
    report = await run_health_checks(
        platform_session,
        platform_database_url=settings.platform_database_url.get_secret_value(),
        file_storage_root=settings.file_storage_root,
        backup_root=settings.backup_root,
        engine_pool=engine_pool,
        disk_usage_fn=disk_usage_fn,
        now=now,
    )
    open_alerts = await list_open_alerts(platform_session)
    return PlatformOpsHealthRead(
        checked_at=report.checked_at,
        overall=_narrow_health_status(report.overall.value),
        components=[
            OpsHealthComponentRead(
                key=item.key,
                label=item.label,
                status=_narrow_health_status(item.status.value),
                summary=item.summary,
                metrics=dict(item.metrics),
            )
            for item in report.components
        ],
        open_alerts=[
            OpsOpenAlertRead(
                id=alert.id,
                alert_key=alert.alert_key,
                category=alert.category,
                severity=_narrow_alert_severity(alert.severity),
                title=alert.title,
                detail=_narrow_scalar_dict(alert.detail),
                first_seen_at=alert.first_seen_at,
                last_seen_at=alert.last_seen_at,
                last_notified_at=alert.last_notified_at,
            )
            for alert in open_alerts
        ],
    )


async def run_health_sweep(
    platform_session_factory: async_sessionmaker[AsyncSession],
    *,
    platform_database_url: str,
    file_storage_root: Path,
    backup_root: Path | None = None,
    engine_pool: TenantEnginePool | None = None,
    disk_usage_fn: DiskUsageFn = shutil.disk_usage,
    now: datetime | None = None,
) -> tuple[HealthReport, AlertSweepResult]:
    """执行一次完整健康巡检并按告警状态机更新 ops_alerts、发送站内通知与平台审计。"""
    async with platform_session_factory() as platform_session, platform_session.begin():
        report = await run_health_checks(
            platform_session,
            platform_database_url=platform_database_url,
            file_storage_root=file_storage_root,
            backup_root=backup_root,
            engine_pool=engine_pool,
            disk_usage_fn=disk_usage_fn,
            now=now,
        )
        sweep = await reconcile_ops_alerts(
            platform_session,
            report.signals,
            now=report.checked_at,
        )
    return report, sweep


async def run_daily_backup_service(
    *,
    platform_database_url: str,
    migration_database_url: str,
    backup_root: Path,
    actor_type: AuditActorType = AuditActorType.SYSTEM,
    os_user: str | None = None,
    hostname: str | None = None,
    now: datetime | None = None,
) -> DailyBackupResult:
    """供周期任务 ops.daily_backup 与 ops backup run CLI 统一调用的每日备份服务入口。"""
    return await run_daily_backup(
        platform_database_url=platform_database_url,
        migration_database_url=migration_database_url,
        backup_root=backup_root,
        actor_type=actor_type,
        os_user=os_user,
        hostname=hostname,
        now=now,
    )
