"""AI 额度孤立预留释放与限流事件清理周期任务（每 5 分钟运行一次，#121 / #122）。"""

from app.ai.quota import release_stale_reservations
from app.modules.ai.schemas import (
    AI_RELEASE_STALE_RESERVATIONS_TASK_NAME,
    AiReleaseStaleReservationsPayload,
)
from app.tasks.contracts import AI_RELEASE_STALE_RESERVATIONS_CONTRACT
from app.tasks.registry import TaskRetryPolicy, register_task
from app.tasks.tenant_context import get_current_task_runtime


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
    """释放超过 10 分钟仍未结算的孤立 AI 额度预留，并清理 1 小时前的单用户限流事件。"""
    _ = payload
    runtime = get_current_task_runtime()
    if runtime is None:
        raise RuntimeError("AI 额度维护任务运行上下文未初始化")
    async with runtime.platform_session_factory() as p_sess, p_sess.begin():
        released_count, deleted_rate_count = await release_stale_reservations(p_sess)
    return released_count + deleted_rate_count


__all__ = [
    "AI_RELEASE_STALE_RESERVATIONS_TASK_NAME",
    "run_release_stale_reservations_task",
]
