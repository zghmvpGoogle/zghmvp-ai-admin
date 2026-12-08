"""平台运维健康检查项登记表与执行器（S7A / #129 / #130 / #131）。

覆盖全部 11 项检查（platform_db、tenant_dbs、worker、queue_backlog、stalled_jobs、
platform_task_failed、user_task_failed、disk_files、disk_backups、backup_age、wal_archive）。
所有指标与摘要严禁包含口令、连接串或业务数据原文。
"""

import json
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Final

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config_registry import (
    OPS_DISK_CRITICAL_PERCENT_KEY,
    OPS_DISK_WARN_PERCENT_KEY,
    OPS_FAILED_TASKS_ALERT_COUNT_KEY,
)
from app.core.config_store import get_config_value
from app.db.platform.ops import OpsAlertSeverity
from app.db.platform.tenants import Tenant, TenantLifecycleStatus
from app.tasks.dispatch import query_queue_health_metrics
from app.tenancy.naming import build_tenant_database_url
from app.tenancy.routing import TenantEnginePool
from app.tenancy.schema_version import get_platform_schema_head, get_tenant_schema_head

type DiskUsageFn = Callable[[str | Path], tuple[int, int, int]]
type HealthMetricScalar = str | int | float | bool | None

QUEUE_BACKLOG_WARN_SECONDS: Final[int] = 10 * 60
QUEUE_BACKLOG_CRITICAL_SECONDS: Final[int] = 30 * 60
STALLED_JOBS_MINUTES: Final[int] = 30
FAILED_TASKS_WINDOW_MINUTES: Final[int] = 60
WORKER_HEARTBEAT_WINDOW_SECONDS: Final[int] = 60
BACKUP_MAX_AGE_HOURS: Final[int] = 26
WAL_ARCHIVE_MAX_AGE_MINUTES: Final[int] = 10
VERIFIED_BACKUP_MARKER_FILENAME: Final[str] = "verified.json"


class ComponentHealthStatus(StrEnum):
    """单个健康检查项及整体运行状态级别。"""

    OK = "ok"
    WARNING = "warning"
    CRITICAL = "critical"


_STATUS_RANK: Final[dict[ComponentHealthStatus, int]] = {
    ComponentHealthStatus.OK: 0,
    ComponentHealthStatus.WARNING: 1,
    ComponentHealthStatus.CRITICAL: 2,
}


def _worst_status(*statuses: ComponentHealthStatus) -> ComponentHealthStatus:
    worst = ComponentHealthStatus.OK
    for status in statuses:
        if _STATUS_RANK[status] > _STATUS_RANK[worst]:
            worst = status
    return worst


@dataclass(frozen=True, slots=True)
class AlertSignal:
    """由健康检查产出的告警信号（交由 app.ops.alerts 状态机去重与通知）。"""

    alert_key: str
    category: str
    severity: OpsAlertSeverity
    title: str
    summary: str
    detail: dict[str, HealthMetricScalar]


@dataclass(frozen=True, slots=True)
class ComponentHealthResult:
    """单个检查项的结构化输出。"""

    key: str
    label: str
    status: ComponentHealthStatus
    summary: str
    metrics: dict[str, HealthMetricScalar]
    signals: tuple[AlertSignal, ...] = ()


@dataclass(frozen=True, slots=True)
class HealthReport:
    """全量健康检查汇总结果。"""

    checked_at: datetime
    overall: ComponentHealthStatus
    components: tuple[ComponentHealthResult, ...]
    signals: tuple[AlertSignal, ...]


def _read_int_config(key: str) -> int:
    value = get_config_value(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise RuntimeError(f"运维阈值配置项 {key} 必须为整数")
    return value


async def _check_platform_db(platform_session: AsyncSession) -> ComponentHealthResult:
    expected_head = get_platform_schema_head()
    try:
        await platform_session.execute(text("SELECT 1"))
        revisions = [
            str(row[0])
            for row in (await platform_session.execute(text("SELECT version_num FROM alembic_version"))).all()
        ]
    except Exception as exc:
        summary = f"平台数据库连接或查询异常（{type(exc).__name__}）"
        return ComponentHealthResult(
            key="platform_db",
            label="平台数据库",
            status=ComponentHealthStatus.CRITICAL,
            summary=summary,
            metrics={"connected": False, "expected_head": expected_head},
            signals=(
                AlertSignal(
                    alert_key="platform_db",
                    category="database",
                    severity=OpsAlertSeverity.CRITICAL,
                    title="平台数据库连接异常",
                    summary=summary,
                    detail={"error_type": type(exc).__name__},
                ),
            ),
        )

    current_rev = revisions[0] if len(revisions) == 1 else None
    if current_rev != expected_head:
        summary = f"平台库迁移版本不匹配（当前：{current_rev or '异常'}，期望：{expected_head}）"
        return ComponentHealthResult(
            key="platform_db",
            label="平台数据库",
            status=ComponentHealthStatus.CRITICAL,
            summary=summary,
            metrics={
                "connected": True,
                "current_revision": current_rev,
                "expected_head": expected_head,
            },
            signals=(
                AlertSignal(
                    alert_key="platform_db",
                    category="database",
                    severity=OpsAlertSeverity.CRITICAL,
                    title="平台库迁移版本不一致",
                    summary=summary,
                    detail={"current_revision": current_rev, "expected_head": expected_head},
                ),
            ),
        )

    return ComponentHealthResult(
        key="platform_db",
        label="平台数据库",
        status=ComponentHealthStatus.OK,
        summary="平台数据库连接正常，迁移版本与代码一致",
        metrics={"connected": True, "current_revision": current_rev, "expected_head": expected_head},
    )


async def _probe_single_tenant_db(
    tenant: Tenant,
    *,
    platform_session: AsyncSession,
    platform_database_url: str,
    engine_pool: TenantEnginePool | None,
) -> tuple[bool, str | None, str | None]:
    """探活单个租户库并读取当前迁移版本；传入连接池时复用共享池并受排空计数保护，不抛出底层连接串。"""
    temp_engine: AsyncEngine | None = None
    try:
        if engine_pool is not None:
            async with engine_pool.borrow_session(
                tenant_id=tenant.id,
                database_name=tenant.database_name,
                platform_session=platform_session,
            ) as tenant_session:
                await tenant_session.execute(text("SELECT 1"))
                rows = (await tenant_session.execute(text("SELECT version_num FROM alembic_version"))).all()
                current_rev = str(rows[0][0]) if len(rows) == 1 else None
                if tenant_session.in_transaction():
                    await tenant_session.rollback()
                return True, current_rev, None

        tenant_url = build_tenant_database_url(platform_database_url, tenant.database_name)
        temp_engine = create_async_engine(tenant_url, poolclass=NullPool, pool_pre_ping=True)
        async with temp_engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
            rows = (await conn.execute(text("SELECT version_num FROM alembic_version"))).all()
            current_rev = str(rows[0][0]) if len(rows) == 1 else None
            return True, current_rev, None
    except Exception as exc:
        return False, None, type(exc).__name__
    finally:
        if temp_engine is not None:
            await temp_engine.dispose()


async def _check_tenant_dbs(
    platform_session: AsyncSession,
    *,
    platform_database_url: str,
    engine_pool: TenantEnginePool | None,
) -> ComponentHealthResult:
    expected_head = get_tenant_schema_head()
    tenants = list(
        (
            await platform_session.execute(
                select(Tenant)
                .where(Tenant.lifecycle_status.in_((TenantLifecycleStatus.READY, TenantLifecycleStatus.MAINTENANCE)))
                .order_by(Tenant.code.asc())
            )
        )
        .scalars()
        .all()
    )

    unreachable_count = 0
    maintenance_count = 0
    behind_head_count = 0
    ready_behind_head_count = 0
    signals: list[AlertSignal] = []

    for tenant in tenants:
        connected, current_rev, error_type = await _probe_single_tenant_db(
            tenant,
            platform_session=platform_session,
            platform_database_url=platform_database_url,
            engine_pool=engine_pool,
        )
        if not connected:
            unreachable_count += 1
            signals.append(
                AlertSignal(
                    alert_key=f"tenant_dbs:{tenant.id}",
                    category="database",
                    severity=OpsAlertSeverity.CRITICAL,
                    title=f"租户库连接失败（{tenant.code}）",
                    summary=f"租户 {tenant.code} 数据库无法连接（{error_type or '未知错误'}）",
                    detail={
                        "tenant_id": str(tenant.id),
                        "tenant_code": tenant.code,
                        "error_type": error_type,
                    },
                )
            )
            continue

        revision_mismatch = current_rev != expected_head or tenant.schema_revision != expected_head
        if revision_mismatch:
            behind_head_count += 1

        if tenant.lifecycle_status is TenantLifecycleStatus.MAINTENANCE:
            maintenance_count += 1
            signals.append(
                AlertSignal(
                    alert_key=f"tenant_dbs:{tenant.id}",
                    category="database",
                    severity=OpsAlertSeverity.WARNING,
                    title=f"租户处于维护中（{tenant.code}）",
                    summary=f"租户 {tenant.code} 当前生命周期为维护中，请核查迁移或恢复状态",
                    detail={
                        "tenant_id": str(tenant.id),
                        "tenant_code": tenant.code,
                        "current_revision": current_rev,
                        "expected_head": expected_head,
                    },
                )
            )
        elif revision_mismatch:
            ready_behind_head_count += 1
            signals.append(
                AlertSignal(
                    alert_key=f"tenant_dbs:{tenant.id}",
                    category="database",
                    severity=OpsAlertSeverity.CRITICAL,
                    title=f"租户库迁移版本不一致（{tenant.code}）",
                    summary=(
                        f"就绪租户 {tenant.code} 迁移版本与代码不匹配"
                        f"（物理库：{current_rev or '异常'}，平台登记：{tenant.schema_revision or '空'}，"
                        f"期望：{expected_head}）"
                    ),
                    detail={
                        "tenant_id": str(tenant.id),
                        "tenant_code": tenant.code,
                        "current_revision": current_rev,
                        "recorded_revision": tenant.schema_revision,
                        "expected_head": expected_head,
                    },
                )
            )

    if unreachable_count > 0 or ready_behind_head_count > 0:
        status = ComponentHealthStatus.CRITICAL
        parts: list[str] = []
        if unreachable_count > 0:
            parts.append(f"{unreachable_count} 个连接失败")
        if behind_head_count > 0:
            parts.append(f"{behind_head_count} 个迁移版本不匹配")
        if maintenance_count > 0:
            parts.append(f"{maintenance_count} 个处于维护中")
        summary = f"共检测 {len(tenants)} 个租户库，{'，'.join(parts)}"
    elif maintenance_count > 0:
        status = ComponentHealthStatus.WARNING
        if behind_head_count > 0:
            summary = (
                f"共检测 {len(tenants)} 个租户库，{maintenance_count} 个处于维护中"
                f"（{behind_head_count} 个迁移版本落后）"
            )
        else:
            summary = f"共检测 {len(tenants)} 个租户库，{maintenance_count} 个处于维护中"
    elif behind_head_count > 0:
        status = ComponentHealthStatus.CRITICAL
        summary = f"共检测 {len(tenants)} 个租户库，{behind_head_count} 个迁移版本不匹配"
    else:
        status = ComponentHealthStatus.OK
        summary = f"全部 {len(tenants)} 个就绪租户库连接正常"

    return ComponentHealthResult(
        key="tenant_dbs",
        label="租户数据库",
        status=status,
        summary=summary,
        metrics={
            "checked_count": len(tenants),
            "unreachable_count": unreachable_count,
            "maintenance_count": maintenance_count,
            "behind_head_count": behind_head_count,
            "ready_behind_head_count": ready_behind_head_count,
            "expected_head": expected_head,
        },
        signals=tuple(signals),
    )


def _check_disk_usage(
    *,
    key: str,
    label: str,
    target_path: Path | None,
    warn_percent: int,
    critical_percent: int,
    disk_usage_fn: DiskUsageFn,
) -> ComponentHealthResult:
    if target_path is None:
        return ComponentHealthResult(
            key=key,
            label=label,
            status=ComponentHealthStatus.OK,
            summary="未配置独立路径，已跳过检查",
            metrics={"configured": False},
        )

    try:
        total, used, free = disk_usage_fn(target_path)
    except OSError as exc:
        summary = f"{label} 目录不可访问（{type(exc).__name__}）"
        return ComponentHealthResult(
            key=key,
            label=label,
            status=ComponentHealthStatus.CRITICAL,
            summary=summary,
            metrics={"configured": True, "accessible": False},
            signals=(
                AlertSignal(
                    alert_key=key,
                    category="disk",
                    severity=OpsAlertSeverity.CRITICAL,
                    title=f"{label}不可访问",
                    summary=summary,
                    detail={"error_type": type(exc).__name__},
                ),
            ),
        )

    used_percent = round((used / total) * 100.0, 1) if total > 0 else 100.0
    free_gb = round(free / (1024**3), 2)
    total_gb = round(total / (1024**3), 2)
    metrics: dict[str, HealthMetricScalar] = {
        "configured": True,
        "accessible": True,
        "used_percent": used_percent,
        "free_gb": free_gb,
        "total_gb": total_gb,
        "warn_percent": warn_percent,
        "critical_percent": critical_percent,
    }

    if used_percent >= critical_percent:
        summary = f"{label}已用 {used_percent}%（剩余 {free_gb} GB），达到临界阈值 {critical_percent}%"
        return ComponentHealthResult(
            key=key,
            label=label,
            status=ComponentHealthStatus.CRITICAL,
            summary=summary,
            metrics=metrics,
            signals=(
                AlertSignal(
                    alert_key=key,
                    category="disk",
                    severity=OpsAlertSeverity.CRITICAL,
                    title=f"{label}空间告急（{used_percent}%）",
                    summary=summary,
                    detail={"used_percent": used_percent, "free_gb": free_gb, "threshold": critical_percent},
                ),
            ),
        )
    if used_percent >= warn_percent:
        summary = f"{label}已用 {used_percent}%（剩余 {free_gb} GB），达到告警阈值 {warn_percent}%"
        return ComponentHealthResult(
            key=key,
            label=label,
            status=ComponentHealthStatus.WARNING,
            summary=summary,
            metrics=metrics,
            signals=(
                AlertSignal(
                    alert_key=key,
                    category="disk",
                    severity=OpsAlertSeverity.WARNING,
                    title=f"{label}空间偏高（{used_percent}%）",
                    summary=summary,
                    detail={"used_percent": used_percent, "free_gb": free_gb, "threshold": warn_percent},
                ),
            ),
        )
    return ComponentHealthResult(
        key=key,
        label=label,
        status=ComponentHealthStatus.OK,
        summary=f"{label}已用 {used_percent}%（剩余 {free_gb} GB）",
        metrics=metrics,
    )


def _check_backup_age(backup_root: Path | None, *, now: datetime) -> ComponentHealthResult:
    if backup_root is None:
        return ComponentHealthResult(
            key="backup_age",
            label="每日备份新鲜度",
            status=ComponentHealthStatus.OK,
            summary="未配置备份根目录，已跳过检查",
            metrics={"configured": False},
        )

    base_dir = backup_root / "base"
    latest_completed_at: datetime | None = None
    latest_backup_date: str | None = None

    if base_dir.is_dir():
        for marker_path in sorted(base_dir.glob(f"*/{VERIFIED_BACKUP_MARKER_FILENAME}")):
            try:
                raw = json.loads(marker_path.read_text(encoding="utf-8"))
                if not isinstance(raw, dict) or raw.get("verified") is not True:
                    continue
                completed_raw = raw.get("completed_at")
                if not isinstance(completed_raw, str):
                    continue
                completed_dt = datetime.fromisoformat(completed_raw)
                if completed_dt.tzinfo is None:
                    completed_dt = completed_dt.replace(tzinfo=UTC)
                if latest_completed_at is None or completed_dt > latest_completed_at:
                    latest_completed_at = completed_dt
                    backup_date = raw.get("backup_date")
                    latest_backup_date = str(backup_date) if backup_date is not None else marker_path.parent.name
            except OSError, ValueError, TypeError:
                continue

    if latest_completed_at is None:
        summary = "未检测到任何已通过校验的每日基础备份"
        return ComponentHealthResult(
            key="backup_age",
            label="每日备份新鲜度",
            status=ComponentHealthStatus.CRITICAL,
            summary=summary,
            metrics={"configured": True, "latest_backup_date": None, "age_hours": None},
            signals=(
                AlertSignal(
                    alert_key="backup_age",
                    category="backup",
                    severity=OpsAlertSeverity.CRITICAL,
                    title="缺失有效每日基础备份",
                    summary=summary,
                    detail={"max_age_hours": BACKUP_MAX_AGE_HOURS},
                ),
            ),
        )

    age_seconds = max(0.0, (now - latest_completed_at).total_seconds())
    age_hours = round(age_seconds / 3600.0, 2)
    metrics: dict[str, HealthMetricScalar] = {
        "configured": True,
        "latest_backup_date": latest_backup_date,
        "age_hours": age_hours,
        "max_age_hours": BACKUP_MAX_AGE_HOURS,
    }
    if age_seconds > BACKUP_MAX_AGE_HOURS * 3600:
        summary = f"最近一次有效每日备份已过期（距今 {age_hours} 小时，上限 {BACKUP_MAX_AGE_HOURS} 小时）"
        return ComponentHealthResult(
            key="backup_age",
            label="每日备份新鲜度",
            status=ComponentHealthStatus.CRITICAL,
            summary=summary,
            metrics=metrics,
            signals=(
                AlertSignal(
                    alert_key="backup_age",
                    category="backup",
                    severity=OpsAlertSeverity.CRITICAL,
                    title="每日备份已超过 26 小时未更新",
                    summary=summary,
                    detail={"age_hours": age_hours, "max_age_hours": BACKUP_MAX_AGE_HOURS},
                ),
            ),
        )
    return ComponentHealthResult(
        key="backup_age",
        label="每日备份新鲜度",
        status=ComponentHealthStatus.OK,
        summary=f"最近有效备份 {latest_backup_date}（距今 {age_hours} 小时）",
        metrics=metrics,
    )


async def _check_wal_archive(platform_session: AsyncSession, *, now: datetime) -> ComponentHealthResult:
    try:
        archive_mode = str((await platform_session.scalar(text("SHOW archive_mode"))) or "off").strip().lower()
    except Exception as exc:
        summary = f"无法读取数据库 WAL 归档模式（{type(exc).__name__}）"
        return ComponentHealthResult(
            key="wal_archive",
            label="WAL 归档状态",
            status=ComponentHealthStatus.CRITICAL,
            summary=summary,
            metrics={"archive_mode": None},
            signals=(
                AlertSignal(
                    alert_key="wal_archive",
                    category="backup",
                    severity=OpsAlertSeverity.CRITICAL,
                    title="WAL 归档状态查询失败",
                    summary=summary,
                    detail={"error_type": type(exc).__name__},
                ),
            ),
        )

    if archive_mode != "on":
        return ComponentHealthResult(
            key="wal_archive",
            label="WAL 归档状态",
            status=ComponentHealthStatus.OK,
            summary="当前实例未开启 WAL 归档（非生产归档模式）",
            metrics={"archive_mode": archive_mode},
        )

    row = (
        await platform_session.execute(
            text(
                """
                SELECT archived_count, last_archived_time, failed_count, last_failed_time, stats_reset
                FROM pg_stat_archiver
                """
            )
        )
    ).one()
    archived_count = int(row.archived_count or 0)
    failed_count = int(row.failed_count or 0)
    last_archived_time: datetime | None = row.last_archived_time
    last_failed_time: datetime | None = row.last_failed_time
    stats_reset: datetime | None = row.stats_reset

    last_archived_age_seconds = (
        max(0, int((now - last_archived_time).total_seconds())) if isinstance(last_archived_time, datetime) else None
    )
    metrics: dict[str, HealthMetricScalar] = {
        "archive_mode": archive_mode,
        "archived_count": archived_count,
        "failed_count": failed_count,
        "last_archived_age_seconds": last_archived_age_seconds,
    }

    if isinstance(last_failed_time, datetime) and (last_archived_time is None or last_failed_time > last_archived_time):
        summary = f"WAL 归档最近执行失败（累计失败 {failed_count} 次），请立即检查备份卷权限与空间"
        return ComponentHealthResult(
            key="wal_archive",
            label="WAL 归档状态",
            status=ComponentHealthStatus.CRITICAL,
            summary=summary,
            metrics=metrics,
            signals=(
                AlertSignal(
                    alert_key="wal_archive",
                    category="backup",
                    severity=OpsAlertSeverity.CRITICAL,
                    title="PostgreSQL WAL 归档失败",
                    summary=summary,
                    detail={"failed_count": failed_count, "archived_count": archived_count},
                ),
            ),
        )

    max_wal_age = timedelta(minutes=WAL_ARCHIVE_MAX_AGE_MINUTES)
    stale_after_archive = isinstance(last_archived_time, datetime) and (now - last_archived_time) > max_wal_age
    stale_never_archived = (
        last_archived_time is None and isinstance(stats_reset, datetime) and (now - stats_reset) > max_wal_age
    )
    if stale_after_archive or stale_never_archived:
        summary = f"超过 {WAL_ARCHIVE_MAX_AGE_MINUTES} 分钟未产生新的成功 WAL 归档"
        return ComponentHealthResult(
            key="wal_archive",
            label="WAL 归档状态",
            status=ComponentHealthStatus.CRITICAL,
            summary=summary,
            metrics=metrics,
            signals=(
                AlertSignal(
                    alert_key="wal_archive",
                    category="backup",
                    severity=OpsAlertSeverity.CRITICAL,
                    title="PostgreSQL WAL 归档超时停滞",
                    summary=summary,
                    detail={
                        "archived_count": archived_count,
                        "last_archived_age_seconds": last_archived_age_seconds,
                    },
                ),
            ),
        )

    return ComponentHealthResult(
        key="wal_archive",
        label="WAL 归档状态",
        status=ComponentHealthStatus.OK,
        summary=f"WAL 归档正常（累计归档 {archived_count} 个段）",
        metrics=metrics,
    )


async def run_health_checks(
    platform_session: AsyncSession,
    *,
    platform_database_url: str,
    file_storage_root: Path,
    backup_root: Path | None = None,
    engine_pool: TenantEnginePool | None = None,
    disk_usage_fn: DiskUsageFn = shutil.disk_usage,
    now: datetime | None = None,
) -> HealthReport:
    """执行全部 11 项运维健康检查并汇总整体状态与告警信号。"""
    current = datetime.now(UTC) if now is None else now
    disk_warn = _read_int_config(OPS_DISK_WARN_PERCENT_KEY)
    disk_critical = _read_int_config(OPS_DISK_CRITICAL_PERCENT_KEY)
    failed_tasks_threshold = _read_int_config(OPS_FAILED_TASKS_ALERT_COUNT_KEY)

    platform_db_res = await _check_platform_db(platform_session)
    tenant_dbs_res = await _check_tenant_dbs(
        platform_session,
        platform_database_url=platform_database_url,
        engine_pool=engine_pool,
    )

    queue_metrics = await query_queue_health_metrics(
        platform_session,
        now=current,
        worker_window_seconds=WORKER_HEARTBEAT_WINDOW_SECONDS,
        stalled_minutes=STALLED_JOBS_MINUTES,
        failed_window_minutes=FAILED_TASKS_WINDOW_MINUTES,
    )

    # 3. worker
    if queue_metrics.active_workers < 1:
        worker_res = ComponentHealthResult(
            key="worker",
            label="异步任务进程",
            status=ComponentHealthStatus.CRITICAL,
            summary=f"最近 {WORKER_HEARTBEAT_WINDOW_SECONDS} 秒内无活跃 Worker 心跳",
            metrics={"active_workers": 0, "window_seconds": WORKER_HEARTBEAT_WINDOW_SECONDS},
            signals=(
                AlertSignal(
                    alert_key="worker",
                    category="queue",
                    severity=OpsAlertSeverity.CRITICAL,
                    title="异步任务 Worker 心跳中断",
                    summary=f"最近 {WORKER_HEARTBEAT_WINDOW_SECONDS} 秒内未检测到活跃 Worker 心跳",
                    detail={"active_workers": 0},
                ),
            ),
        )
    else:
        worker_res = ComponentHealthResult(
            key="worker",
            label="异步任务进程",
            status=ComponentHealthStatus.OK,
            summary=f"当前有 {queue_metrics.active_workers} 个活跃 Worker 在线",
            metrics={
                "active_workers": queue_metrics.active_workers,
                "window_seconds": WORKER_HEARTBEAT_WINDOW_SECONDS,
            },
        )

    # 4. queue_backlog
    age_sec = queue_metrics.oldest_todo_age_seconds
    backlog_metrics: dict[str, HealthMetricScalar] = {
        "todo_count": queue_metrics.todo_count,
        "oldest_todo_age_seconds": age_sec,
    }
    if age_sec is not None and age_sec > QUEUE_BACKLOG_CRITICAL_SECONDS:
        age_min = round(age_sec / 60.0, 1)
        summary = f"待执行作业严重积压：共 {queue_metrics.todo_count} 条，最老已等待 {age_min} 分钟"
        backlog_res = ComponentHealthResult(
            key="queue_backlog",
            label="队列积压",
            status=ComponentHealthStatus.CRITICAL,
            summary=summary,
            metrics=backlog_metrics,
            signals=(
                AlertSignal(
                    alert_key="queue_backlog",
                    category="queue",
                    severity=OpsAlertSeverity.CRITICAL,
                    title="异步任务队列严重积压",
                    summary=summary,
                    detail={"todo_count": queue_metrics.todo_count, "oldest_todo_age_seconds": age_sec},
                ),
            ),
        )
    elif age_sec is not None and age_sec > QUEUE_BACKLOG_WARN_SECONDS:
        age_min = round(age_sec / 60.0, 1)
        summary = f"待执行作业积压：共 {queue_metrics.todo_count} 条，最老已等待 {age_min} 分钟"
        backlog_res = ComponentHealthResult(
            key="queue_backlog",
            label="队列积压",
            status=ComponentHealthStatus.WARNING,
            summary=summary,
            metrics=backlog_metrics,
            signals=(
                AlertSignal(
                    alert_key="queue_backlog",
                    category="queue",
                    severity=OpsAlertSeverity.WARNING,
                    title="异步任务队列存在积压",
                    summary=summary,
                    detail={"todo_count": queue_metrics.todo_count, "oldest_todo_age_seconds": age_sec},
                ),
            ),
        )
    else:
        backlog_res = ComponentHealthResult(
            key="queue_backlog",
            label="队列积压",
            status=ComponentHealthStatus.OK,
            summary=f"当前待执行作业 {queue_metrics.todo_count} 条，无明显积压",
            metrics=backlog_metrics,
        )

    # 5. stalled_jobs
    if queue_metrics.stalled_doing_count >= 1:
        summary = f"检测到 {queue_metrics.stalled_doing_count} 个执行超过 {STALLED_JOBS_MINUTES} 分钟的卡死作业"
        stalled_res = ComponentHealthResult(
            key="stalled_jobs",
            label="卡死作业",
            status=ComponentHealthStatus.WARNING,
            summary=summary,
            metrics={
                "stalled_doing_count": queue_metrics.stalled_doing_count,
                "threshold_minutes": STALLED_JOBS_MINUTES,
            },
            signals=(
                AlertSignal(
                    alert_key="stalled_jobs",
                    category="queue",
                    severity=OpsAlertSeverity.WARNING,
                    title="检测到疑似卡死的异步作业",
                    summary=summary,
                    detail={"stalled_doing_count": queue_metrics.stalled_doing_count},
                ),
            ),
        )
    else:
        stalled_res = ComponentHealthResult(
            key="stalled_jobs",
            label="卡死作业",
            status=ComponentHealthStatus.OK,
            summary="无超过 30 分钟的卡死作业",
            metrics={"stalled_doing_count": 0, "threshold_minutes": STALLED_JOBS_MINUTES},
        )

    # 6. platform_task_failed
    if queue_metrics.recent_platform_failed_count >= 1:
        summary = (
            f"近 {FAILED_TASKS_WINDOW_MINUTES} 分钟有 "
            f"{queue_metrics.recent_platform_failed_count} 条平台系统任务执行失败"
        )
        platform_failed_res = ComponentHealthResult(
            key="platform_task_failed",
            label="平台系统任务",
            status=ComponentHealthStatus.CRITICAL,
            summary=summary,
            metrics={
                "failed_count": queue_metrics.recent_platform_failed_count,
                "window_minutes": FAILED_TASKS_WINDOW_MINUTES,
            },
            signals=(
                AlertSignal(
                    alert_key="platform_task_failed",
                    category="tasks",
                    severity=OpsAlertSeverity.CRITICAL,
                    title="平台系统任务执行失败",
                    summary=summary,
                    detail={"failed_count": queue_metrics.recent_platform_failed_count},
                ),
            ),
        )
    else:
        platform_failed_res = ComponentHealthResult(
            key="platform_task_failed",
            label="平台系统任务",
            status=ComponentHealthStatus.OK,
            summary=f"近 {FAILED_TASKS_WINDOW_MINUTES} 分钟无平台系统任务失败",
            metrics={"failed_count": 0, "window_minutes": FAILED_TASKS_WINDOW_MINUTES},
        )

    # 7. user_task_failed
    if queue_metrics.recent_user_failed_count >= failed_tasks_threshold:
        summary = (
            f"近 {FAILED_TASKS_WINDOW_MINUTES} 分钟用户/租户任务失败 {queue_metrics.recent_user_failed_count} 条"
            f"（告警阈值 {failed_tasks_threshold} 条）"
        )
        user_failed_res = ComponentHealthResult(
            key="user_task_failed",
            label="用户与租户任务",
            status=ComponentHealthStatus.WARNING,
            summary=summary,
            metrics={
                "failed_count": queue_metrics.recent_user_failed_count,
                "threshold": failed_tasks_threshold,
                "window_minutes": FAILED_TASKS_WINDOW_MINUTES,
            },
            signals=(
                AlertSignal(
                    alert_key="user_task_failed",
                    category="tasks",
                    severity=OpsAlertSeverity.WARNING,
                    title="用户与租户任务出现批量失败",
                    summary=summary,
                    detail={
                        "failed_count": queue_metrics.recent_user_failed_count,
                        "threshold": failed_tasks_threshold,
                    },
                ),
            ),
        )
    else:
        user_failed_res = ComponentHealthResult(
            key="user_task_failed",
            label="用户与租户任务",
            status=ComponentHealthStatus.OK,
            summary=(
                f"近 {FAILED_TASKS_WINDOW_MINUTES} 分钟用户/租户任务失败 {queue_metrics.recent_user_failed_count} 条"
            ),
            metrics={
                "failed_count": queue_metrics.recent_user_failed_count,
                "threshold": failed_tasks_threshold,
                "window_minutes": FAILED_TASKS_WINDOW_MINUTES,
            },
        )

    # 8 & 9. disk_files / disk_backups
    disk_files_res = _check_disk_usage(
        key="disk_files",
        label="文件存储磁盘",
        target_path=file_storage_root,
        warn_percent=disk_warn,
        critical_percent=disk_critical,
        disk_usage_fn=disk_usage_fn,
    )
    disk_backups_res = _check_disk_usage(
        key="disk_backups",
        label="备份存储磁盘",
        target_path=backup_root,
        warn_percent=disk_warn,
        critical_percent=disk_critical,
        disk_usage_fn=disk_usage_fn,
    )

    # 10 & 11. backup_age / wal_archive
    backup_age_res = _check_backup_age(backup_root, now=current)
    wal_archive_res = await _check_wal_archive(platform_session, now=current)

    components = (
        platform_db_res,
        tenant_dbs_res,
        worker_res,
        backlog_res,
        stalled_res,
        platform_failed_res,
        user_failed_res,
        disk_files_res,
        disk_backups_res,
        backup_age_res,
        wal_archive_res,
    )
    overall = _worst_status(*(item.status for item in components))
    all_signals = tuple(sig for item in components for sig in item.signals)
    return HealthReport(
        checked_at=current,
        overall=overall,
        components=components,
        signals=all_signals,
    )


__all__ = [
    "BACKUP_MAX_AGE_HOURS",
    "FAILED_TASKS_WINDOW_MINUTES",
    "QUEUE_BACKLOG_CRITICAL_SECONDS",
    "QUEUE_BACKLOG_WARN_SECONDS",
    "STALLED_JOBS_MINUTES",
    "VERIFIED_BACKUP_MARKER_FILENAME",
    "WAL_ARCHIVE_MAX_AGE_MINUTES",
    "WORKER_HEARTBEAT_WINDOW_SECONDS",
    "AlertSignal",
    "ComponentHealthResult",
    "ComponentHealthStatus",
    "DiskUsageFn",
    "HealthMetricScalar",
    "HealthReport",
    "run_health_checks",
]
