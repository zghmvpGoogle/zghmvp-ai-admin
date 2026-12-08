"""季度权限复核与非活跃成员自动停用 Procrastinate 周期任务薄封装（v2 S7B-2）。"""

from app.modules.access_reviews import service as access_reviews_service
from app.modules.access_reviews.schemas import (
    ACCESS_REVIEW_QUARTERLY_SWEEP_TASK_NAME,
    INACTIVE_MEMBER_SWEEP_TASK_NAME,
    PeriodicAccessReviewPayload,
)
from app.tasks.contracts import (
    ACCESS_REVIEW_QUARTERLY_SWEEP_CONTRACT,
    INACTIVE_MEMBER_SWEEP_CONTRACT,
)
from app.tasks.registry import TaskRetryPolicy, register_task
from app.tasks.tenant_context import get_current_task_runtime


@register_task(
    name=ACCESS_REVIEW_QUARTERLY_SWEEP_CONTRACT.name,
    payload_models=ACCESS_REVIEW_QUARTERLY_SWEEP_CONTRACT.payload_models,
    retry_policy=TaskRetryPolicy(max_retries=2, exponential_wait_seconds=60),
    queue=ACCESS_REVIEW_QUARTERLY_SWEEP_CONTRACT.queue,
    lock="access_review:quarterly_sweep",
    periodic_cron="0 2 1 1,4,7,10 *",
    periodic_tz="Asia/Shanghai",
)
async def run_quarterly_access_review_sweep_task(payload: PeriodicAccessReviewPayload) -> int:
    """每季度首日 02:00（Asia/Shanghai）为全部就绪租户幂等生成当季权限复核批次。"""
    _ = payload
    runtime = get_current_task_runtime()
    if runtime is None:
        raise RuntimeError("季度权限复核任务运行上下文未初始化")
    result = await access_reviews_service.sweep_quarterly_access_reviews(
        runtime.platform_session_factory,
        engine_pool=runtime.engine_pool,
    )
    return result.created_count


@register_task(
    name=INACTIVE_MEMBER_SWEEP_CONTRACT.name,
    payload_models=INACTIVE_MEMBER_SWEEP_CONTRACT.payload_models,
    retry_policy=TaskRetryPolicy(max_retries=2, exponential_wait_seconds=60),
    queue=INACTIVE_MEMBER_SWEEP_CONTRACT.queue,
    lock="security:inactive_member_sweep",
    periodic_cron="30 2 * * *",
    periodic_tz="Asia/Shanghai",
)
async def run_inactive_member_sweep_task(payload: PeriodicAccessReviewPayload) -> int:
    """每日 02:30（Asia/Shanghai）巡检全部就绪租户，自动停用长期未登录成员关系并保底最后一名租户管理员。"""
    _ = payload
    runtime = get_current_task_runtime()
    if runtime is None:
        raise RuntimeError("非活跃成员自动停用任务运行上下文未初始化")
    result = await access_reviews_service.sweep_inactive_members(
        runtime.platform_session_factory,
        engine_pool=runtime.engine_pool,
    )
    return result.total_disabled


__all__ = [
    "ACCESS_REVIEW_QUARTERLY_SWEEP_TASK_NAME",
    "INACTIVE_MEMBER_SWEEP_TASK_NAME",
    "run_inactive_member_sweep_task",
    "run_quarterly_access_review_sweep_task",
]
