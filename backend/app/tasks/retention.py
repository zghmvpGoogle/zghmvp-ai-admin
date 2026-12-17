"""审计分区与文件留存清理 Procrastinate 薄任务封装（#100 / #103）。"""

from pathlib import Path

from app.core.errors import AppError
from app.core.settings import load_settings
from app.modules.audit import service as audit_service
from app.modules.audit.schemas import (
    AUDIT_PLATFORM_RETENTION_TASK_NAME,
    RETENTION_TENANT_FANOUT_TASK_NAME,
    RETENTION_TENANT_SWEEP_TASK_NAME,
    PeriodicRetentionPayload,
    TenantRetentionSweepPayload,
)
from app.tasks.contracts import (
    AUDIT_PLATFORM_RETENTION_CONTRACT,
    RETENTION_TENANT_FANOUT_CONTRACT,
    RETENTION_TENANT_SWEEP_CONTRACT,
)
from app.tasks.registry import TaskRetryPolicy, register_task
from app.tasks.tenant_context import (
    TenantTaskMaintenanceError,
    TenantTaskUnavailableError,
    _translate_tenant_access_error,
    get_current_task_runtime,
)


def _resolve_storage_root(runtime_root: Path | None) -> Path:
    if runtime_root is not None:
        return runtime_root
    return load_settings().file_storage_root


@register_task(
    name=AUDIT_PLATFORM_RETENTION_CONTRACT.name,
    payload_models=AUDIT_PLATFORM_RETENTION_CONTRACT.payload_models,
    retry_policy=TaskRetryPolicy(max_retries=2, exponential_wait_seconds=30),
    queue=AUDIT_PLATFORM_RETENTION_CONTRACT.queue,
    lock="retention:platform",
    periodic_cron="10 3 * * *",
    periodic_tz="Asia/Shanghai",
)
async def run_platform_audit_retention_task(payload: PeriodicRetentionPayload) -> int:
    """每日 03:10（Asia/Shanghai）执行平台审计分区预创建与到期分区清理。"""
    _ = payload
    runtime = get_current_task_runtime()
    if runtime is None:
        raise RuntimeError("留存清理任务运行上下文未初始化")
    storage_root = _resolve_storage_root(runtime.file_storage_root)
    result = await audit_service.run_platform_audit_retention(
        runtime.platform_session_factory,
        storage_root=storage_root,
    )
    return (
        len(result.dropped_partitions)
        + result.announcement_receipts_purged
        + result.staged_files_purged
        + result.deleted_files_purged
        + result.orphan_files_deleted
        + result.orphan_tenant_dirs_deleted
        + result.analysis_fairness_slots_purged
        + result.share_rate_limit_hits_purged
    )


@register_task(
    name=RETENTION_TENANT_FANOUT_CONTRACT.name,
    payload_models=RETENTION_TENANT_FANOUT_CONTRACT.payload_models,
    retry_policy=TaskRetryPolicy(max_retries=2, exponential_wait_seconds=30),
    queue=RETENTION_TENANT_FANOUT_CONTRACT.queue,
    lock="retention:fanout",
    periodic_cron="20 3 * * *",
    periodic_tz="Asia/Shanghai",
)
async def run_tenant_retention_fanout_task(payload: PeriodicRetentionPayload) -> int:
    """每日 03:20（Asia/Shanghai）为全部可用就绪租户幂等扇出 retention.tenant_sweep。"""
    _ = payload
    runtime = get_current_task_runtime()
    if runtime is None:
        raise RuntimeError("留存扇出任务运行上下文未初始化")
    result = await audit_service.fanout_tenant_retention(runtime.platform_session_factory)
    return result.enqueued_count


@register_task(
    name=RETENTION_TENANT_SWEEP_CONTRACT.name,
    payload_models=RETENTION_TENANT_SWEEP_CONTRACT.payload_models,
    retry_policy=TaskRetryPolicy(max_retries=2, exponential_wait_seconds=30),
    queue=RETENTION_TENANT_SWEEP_CONTRACT.queue,
)
async def run_tenant_retention_sweep_task(payload: TenantRetentionSweepPayload) -> int:
    """执行单租户审计分区、三类到期文件与 24h 孤立磁盘文件留存清理。"""
    runtime = get_current_task_runtime()
    if runtime is None:
        raise RuntimeError("单租户留存清理任务运行上下文未初始化")
    storage_root = _resolve_storage_root(runtime.file_storage_root)
    try:
        result = await audit_service.run_tenant_retention_sweep(
            runtime.platform_session_factory,
            tenant_id=payload.tenant_id,
            storage_root=storage_root,
            engine_pool=runtime.engine_pool,
        )
        return (
            len(result.ops_dropped)
            + len(result.access_dropped)
            + result.expired_exports_purged
            + result.staged_files_purged
            + result.deleted_files_purged
            + result.orphan_files_deleted
            + result.announcement_receipts_purged
            + result.ai_conversations_purged
            + result.ai_model_calls_purged
            + result.expired_multipart_sessions_cleaned
            + result.orphan_multipart_dirs_deleted
            + result.share_link_access_logs_purged
            + result.share_links_purged
            + result.node_cache_entries_purged
        )
    except TenantTaskMaintenanceError, TenantTaskUnavailableError:
        raise
    except AppError as exc:
        raise _translate_tenant_access_error(exc) from None


__all__ = [
    "AUDIT_PLATFORM_RETENTION_TASK_NAME",
    "RETENTION_TENANT_FANOUT_TASK_NAME",
    "RETENTION_TENANT_SWEEP_TASK_NAME",
    "run_platform_audit_retention_task",
    "run_tenant_retention_fanout_task",
    "run_tenant_retention_sweep_task",
]
