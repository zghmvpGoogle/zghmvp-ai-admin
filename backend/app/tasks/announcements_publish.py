"""公告收件快照生成与激活 Procrastinate 薄任务封装（租户 + 平台，#116 S5B-P2b）。"""

from app.core.errors import AppError
from app.modules.announcements import service as announcements_service
from app.modules.announcements.schemas import (
    ANNOUNCEMENT_PUBLISH_TASK_NAME,
    PLATFORM_ANNOUNCEMENT_PUBLISH_TASK_NAME,
    AnnouncementPublishPayload,
    PlatformAnnouncementPublishPayload,
)
from app.tasks.contracts import (
    ANNOUNCEMENT_PUBLISH_CONTRACT,
    PLATFORM_ANNOUNCEMENT_PUBLISH_CONTRACT,
)
from app.tasks.registry import TaskRetryPolicy, register_task
from app.tasks.tenant_context import (
    TenantTaskMaintenanceError,
    TenantTaskUnavailableError,
    _translate_tenant_access_error,
    get_current_task_runtime,
)


@register_task(
    name=ANNOUNCEMENT_PUBLISH_CONTRACT.name,
    payload_models=ANNOUNCEMENT_PUBLISH_CONTRACT.payload_models,
    retry_policy=TaskRetryPolicy(max_retries=3, exponential_wait_seconds=10),
    queue=ANNOUNCEMENT_PUBLISH_CONTRACT.queue,
)
async def run_announcement_publish_task(payload: AnnouncementPublishPayload) -> int:
    """执行租户公告收件快照生成、替代旧版与激活（幂等可重试）。"""
    runtime = get_current_task_runtime()
    if runtime is None:
        raise RuntimeError("公告发布任务运行上下文未初始化")
    try:
        return await announcements_service.execute_tenant_publish_task(
            runtime.platform_session_factory,
            payload=payload,
            engine_pool=runtime.engine_pool,
        )
    except TenantTaskMaintenanceError, TenantTaskUnavailableError:
        raise
    except AppError as exc:
        raise _translate_tenant_access_error(exc) from None


@register_task(
    name=PLATFORM_ANNOUNCEMENT_PUBLISH_CONTRACT.name,
    payload_models=PLATFORM_ANNOUNCEMENT_PUBLISH_CONTRACT.payload_models,
    retry_policy=TaskRetryPolicy(max_retries=3, exponential_wait_seconds=10),
    queue=PLATFORM_ANNOUNCEMENT_PUBLISH_CONTRACT.queue,
)
async def run_platform_announcement_publish_task(payload: PlatformAnnouncementPublishPayload) -> int:
    """执行平台公告跨租户去重收件快照生成、替代旧版与激活（幂等可重试）。"""
    runtime = get_current_task_runtime()
    if runtime is None:
        raise RuntimeError("平台公告发布任务运行上下文未初始化")
    return await announcements_service.execute_platform_publish_task(
        runtime.platform_session_factory,
        payload=payload,
    )


__all__ = [
    "ANNOUNCEMENT_PUBLISH_TASK_NAME",
    "PLATFORM_ANNOUNCEMENT_PUBLISH_TASK_NAME",
    "run_announcement_publish_task",
    "run_platform_announcement_publish_task",
]
