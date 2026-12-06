"""平台运维周期任务 Procrastinate 薄封装（ops.health_sweep / ops.daily_backup，S7A / #129）。"""

from pathlib import Path

from app.core.settings import load_settings
from app.modules.ops import service as ops_service
from app.modules.ops.schemas import (
    OPS_DAILY_BACKUP_TASK_NAME,
    OPS_HEALTH_SWEEP_TASK_NAME,
    PeriodicOpsPayload,
)
from app.tasks.contracts import (
    OPS_DAILY_BACKUP_CONTRACT,
    OPS_HEALTH_SWEEP_CONTRACT,
)
from app.tasks.registry import TaskRetryPolicy, register_task
from app.tasks.tenant_context import get_current_task_runtime


def _resolve_storage_root(runtime_root: Path | None) -> Path:
    if runtime_root is not None:
        return runtime_root
    return load_settings().file_storage_root


@register_task(
    name=OPS_HEALTH_SWEEP_CONTRACT.name,
    payload_models=OPS_HEALTH_SWEEP_CONTRACT.payload_models,
    retry_policy=TaskRetryPolicy(max_retries=1, exponential_wait_seconds=15),
    queue=OPS_HEALTH_SWEEP_CONTRACT.queue,
    lock="ops:health_sweep",
    periodic_cron="*/5 * * * *",
    periodic_tz="Asia/Shanghai",
)
async def run_ops_health_sweep_task(payload: PeriodicOpsPayload) -> int:
    """每 5 分钟（Asia/Shanghai）执行 11 项健康巡检并按告警状态机通知平台管理员。"""
    _ = payload
    runtime = get_current_task_runtime()
    if runtime is None:
        raise RuntimeError("运维健康巡检任务运行上下文未初始化")
    storage_root = _resolve_storage_root(runtime.file_storage_root)
    platform_url = runtime.platform_database_url or load_settings().platform_database_url.get_secret_value()
    _, sweep = await ops_service.run_health_sweep(
        runtime.platform_session_factory,
        platform_database_url=platform_url,
        file_storage_root=storage_root,
        backup_root=runtime.backup_root,
        engine_pool=runtime.engine_pool,
    )
    return sweep.active_count


@register_task(
    name=OPS_DAILY_BACKUP_CONTRACT.name,
    payload_models=OPS_DAILY_BACKUP_CONTRACT.payload_models,
    retry_policy=TaskRetryPolicy(max_retries=1, exponential_wait_seconds=60),
    queue=OPS_DAILY_BACKUP_CONTRACT.queue,
    lock="ops:daily_backup",
    periodic_cron="30 3 * * *",
    periodic_tz="Asia/Shanghai",
)
async def run_ops_daily_backup_task(payload: PeriodicOpsPayload) -> int:
    """每日 03:30（Asia/Shanghai）经迁移账号执行物理基础备份、逐库导出与过期清理。"""
    _ = payload
    runtime = get_current_task_runtime()
    if runtime is None:
        raise RuntimeError("每日备份任务运行上下文未初始化")
    migration_url = runtime.migration_database_url
    if not migration_url:
        raise RuntimeError("缺少迁移账号连接地址 MIGRATION_DATABASE_URL，无法执行每日自动备份")
    backup_root = runtime.backup_root
    if backup_root is None:
        raise RuntimeError("缺少备份根目录配置 BACKUP_ROOT，无法执行每日自动备份")
    platform_url = runtime.platform_database_url or load_settings().platform_database_url.get_secret_value()
    result = await ops_service.run_daily_backup_service(
        platform_database_url=platform_url,
        migration_database_url=migration_url,
        backup_root=backup_root,
    )
    return result.dump_count


__all__ = [
    "OPS_DAILY_BACKUP_TASK_NAME",
    "OPS_HEALTH_SWEEP_TASK_NAME",
    "run_ops_daily_backup_task",
    "run_ops_health_sweep_task",
]
