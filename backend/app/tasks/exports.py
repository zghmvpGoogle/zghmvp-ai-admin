"""异步导出任务及中断对账。生成不自动重试，按已提交的租户记录恢复任务中心。"""

import logging
from pathlib import Path
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

# 导入员工模块以触发 users.employees 导出数据源注册
import app.modules.users.service as _users_service  # noqa: F401
from app.core.errors import AppError
from app.core.settings import load_settings
from app.modules.exports import service as exports_service
from app.modules.exports.schemas import EXPORT_GENERATE_TASK_NAME, ExportGeneratePayload
from app.tasks.contracts import EXPORT_GENERATE_CONTRACT
from app.tasks.registry import NO_RETRY, TaskReconciliationRequired, register_task
from app.tasks.tenant_context import (
    TenantTaskMaintenanceError,
    TenantTaskUnavailableError,
    _translate_tenant_access_error,
    get_current_task_runtime,
)
from app.tenancy import TenantEnginePool, open_tenant_session

logger = logging.getLogger(__name__)

# 远高于 WORKER_STALE_SECONDS（120 秒）的保守失联 worker 清理阈值（300 秒 = 连续丢失 30 次 10 秒心跳）：
# 既避免活 worker 瞬时心跳抖动被误判，又确保 <30s 快速重启或多 worker 单点崩溃后的死 worker 必然被周期清理。
STALLED_WORKER_PRUNE_SECONDS = 300


async def prune_stalled_workers(
    platform_session_factory: async_sessionmaker[AsyncSession],
    *,
    stale_seconds: int = STALLED_WORKER_PRUNE_SECONDS,
) -> tuple[int, ...]:
    """按保守阈值周期清理失联 Procrastinate worker 记录，使已死进程的 doing 导出经 ON DELETE SET NULL 进入对账回收。"""
    async with platform_session_factory() as ps, ps.begin():
        pruned_ids = tuple(
            int(wid)
            for wid in (
                await ps.scalars(
                    text("SELECT worker_id FROM procrastinate_prune_stalled_workers_v1(:timeout)"),
                    {"timeout": float(stale_seconds)},
                )
            ).all()
        )
    if pruned_ids:
        logger.warning(
            "已按保守阈值清理失联任务 worker 记录",
            extra={"pruned_worker_count": len(pruned_ids), "stale_seconds": stale_seconds},
        )
    return pruned_ids


async def reconcile_interrupted_exports(
    tenant_id: UUID,
    platform_session_factory: async_sessionmaker[AsyncSession],
    *,
    engine_pool: TenantEnginePool | None,
    prune_stalled: bool = True,
) -> None:
    """只回收当前运行序号对应的失联或终态作业；先按保守阈值清理已死 worker，再跳过活 worker 与持行锁事务。"""
    if prune_stalled:
        await prune_stalled_workers(platform_session_factory)
    async with platform_session_factory() as ps, ps.begin():
        abandoned = (
            await ps.execute(
                text("""
                SELECT d.business_op_id, j.id, j.status
                FROM task_dispatches d
                JOIN procrastinate_jobs j ON j.id = d.procrastinate_job_id
                LEFT JOIN procrastinate_workers w ON w.id = j.worker_id
                WHERE d.tenant_id = :tenant AND d.task_name = :task
                  AND d.status IN ('queued', 'running') AND d.voided_by_restore_run_id IS NULL
                  AND (
                      j.status IN ('failed', 'aborted', 'cancelled', 'succeeded')
                      OR (j.status = 'doing' AND w.id IS NULL)
                  )
                ORDER BY d.id FOR UPDATE OF d, j SKIP LOCKED
            """),
                {"tenant": tenant_id, "task": EXPORT_GENERATE_TASK_NAME},
            )
        ).all()
        if not abandoned:
            return
        # 先提交租户库。平台库若在提交时断连，下一轮仍能按租户终态幂等补写；单条缺失行以保存点隔离并记录告警。
        async with open_tenant_session(tenant_id, platform_session=ps, engine_pool=engine_pool) as ts, ts.begin():
            for row in abandoned:
                try:
                    async with ps.begin_nested(), ts.begin_nested():
                        succeeded = await exports_service.reconcile_export_job(
                            ps, ts, tenant_id=tenant_id, business_op_id=row.business_op_id
                        )
                        if succeeded is not None and row.status == "doing":
                            await ps.execute(
                                text(
                                    "SELECT procrastinate_finish_job_v1("
                                    ":id, CAST(:state AS procrastinate_job_status), false)"
                                ),
                                {"id": row.id, "state": "succeeded" if succeeded else "failed"},
                            )
                except Exception as exc:
                    logger.error(
                        "导出对账单条处理失败，已跳过异常记录并继续处理同租户其余作业",
                        extra={
                            "tenant_id": str(tenant_id),
                            "business_op_id": str(row.business_op_id),
                            "procrastinate_job_id": int(row.id),
                            "exception_type": type(exc).__qualname__,
                        },
                        exc_info=True,
                    )


def _resolve_storage_root(runtime_root: Path | None) -> Path:
    if runtime_root is not None:
        return runtime_root
    return load_settings().file_storage_root


@register_task(
    name=EXPORT_GENERATE_CONTRACT.name,
    payload_models=EXPORT_GENERATE_CONTRACT.payload_models,
    retry_policy=NO_RETRY,
    queue=EXPORT_GENERATE_CONTRACT.queue,
)
async def run_export_generate_task(payload: ExportGeneratePayload) -> bool:
    """执行正式导出异步生成任务（不自动重试；租户不可用/维护按受控异常分类记录）。"""
    runtime = get_current_task_runtime()
    if runtime is None:
        raise RuntimeError("导出任务运行上下文未初始化")
    storage_root = _resolve_storage_root(runtime.file_storage_root)
    try:
        return await exports_service.execute_export_generate_task(
            platform_session_factory=runtime.platform_session_factory,
            payload=payload,
            storage_root=storage_root,
            engine_pool=runtime.engine_pool,
        )
    except TenantTaskMaintenanceError, TenantTaskUnavailableError:
        raise
    except AppError as exc:
        raise _translate_tenant_access_error(exc) from None
    except Exception as exc:
        # 租户可能已经提交 ready，不能让通用异常处理抢先写入失败通知。
        raise TaskReconciliationRequired("导出任务待核对租户库终态") from exc


__all__ = [
    "EXPORT_GENERATE_TASK_NAME",
    "STALLED_WORKER_PRUNE_SECONDS",
    "prune_stalled_workers",
    "reconcile_interrupted_exports",
    "run_export_generate_task",
]
