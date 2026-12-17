"""AI 额度孤立预留释放与限流事件清理周期任务（每 5 分钟运行一次，#121 / #122 / BL-032D）。"""

import logging

from sqlalchemy import select

from app.ai.budget import release_stale_cny_budget_reservations
from app.ai.quota import release_stale_reservations
from app.db.platform.tenants import Tenant, TenantLifecycleStatus
from app.modules.ai.schemas import (
    AI_RELEASE_STALE_RESERVATIONS_TASK_NAME,
    AiReleaseStaleReservationsPayload,
)
from app.tasks.contracts import AI_RELEASE_STALE_RESERVATIONS_CONTRACT
from app.tasks.registry import TaskRetryPolicy, register_task
from app.tasks.tenant_context import get_current_task_runtime
from app.tenancy import open_tenant_session

logger = logging.getLogger(__name__)


@register_task(
    name=AI_RELEASE_STALE_RESERVATIONS_CONTRACT.name,
    payload_models=AI_RELEASE_STALE_RESERVATIONS_CONTRACT.payload_models,
    retry_policy=TaskRetryPolicy(max_retries=2, exponential_wait_seconds=30),
    queue=AI_RELEASE_STALE_RESERVATIONS_CONTRACT.queue,
    lock="ai:release_stale_reservations",
    periodic_cron="*/5 * * * *",
    periodic_tz="Asia/Shanghai",
)
async def run_release_stale_reservations_task(payload: AiReleaseStaleReservationsPayload) -> int:
    """释放超过 10 分钟仍未结算的孤立平台/租户 AI 预留，并清理 1 小时前的单用户限流事件。"""
    _ = payload
    runtime = get_current_task_runtime()
    if runtime is None:
        raise RuntimeError("AI 额度维护任务运行上下文未初始化")
    async with runtime.platform_session_factory() as p_sess, p_sess.begin():
        released_count, deleted_rate_count = await release_stale_reservations(p_sess)
        ready_tenant_ids = list(
            (
                await p_sess.scalars(select(Tenant.id).where(Tenant.lifecycle_status == TenantLifecycleStatus.READY))
            ).all()
        )

    tenant_budget_released = 0
    for tid in ready_tenant_ids:
        try:
            async with runtime.platform_session_factory() as p_sess:
                async with open_tenant_session(
                    tid,
                    platform_session=p_sess,
                    engine_pool=runtime.engine_pool,
                ) as t_sess:
                    tenant_budget_released += await release_stale_cny_budget_reservations(t_sess)
                    await t_sess.commit()
                await p_sess.rollback()
        except Exception as exc:
            logger.warning(
                "清理租户孤立 AI CNY 预算预留失败（跳过当前租户，不阻断其余租户）",
                extra={"tenant_id": str(tid), "error_type": type(exc).__name__},
            )
    return released_count + deleted_rate_count + tenant_budget_released


__all__ = [
    "AI_RELEASE_STALE_RESERVATIONS_TASK_NAME",
    "run_release_stale_reservations_task",
]
