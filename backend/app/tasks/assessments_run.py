"""月度考核正式计算异步任务薄封装：解析运行上下文并委托 app.modules.assessments.service 执行。"""

from pathlib import Path

from procrastinate.job_context import JobContext
from sqlalchemy import select

from app.core.errors import AppError, ErrorCode
from app.core.secret_box import SecretBox
from app.core.settings import Settings, load_settings
from app.db.platform.task_dispatches import TaskDispatch
from app.modules.assessments import service as assessments_service
from app.modules.assessments.schemas import (
    ASSESSMENT_RUN_EXECUTE_TASK_NAME,
    AssessmentRunExecutePayload,
)
from app.tasks.contracts import ASSESSMENT_RUN_EXECUTE_CONTRACT
from app.tasks.registry import TaskNonRetryableError, TaskRetryPolicy, register_task
from app.tasks.tenant_context import (
    TenantTaskMaintenanceError,
    TenantTaskUnavailableError,
    _translate_tenant_access_error,
    get_current_task_runtime,
)


def _resolve_runtime_settings(
    runtime_root: Path | None,
    runtime_secret_box: SecretBox | None,
    runtime_platform_db_url: str | None,
) -> tuple[Path, SecretBox, str | None, Settings | None]:
    if runtime_root is not None and runtime_secret_box is not None and runtime_platform_db_url is not None:
        return runtime_root, runtime_secret_box, runtime_platform_db_url, None
    loaded = load_settings()
    return (
        runtime_root if runtime_root is not None else loaded.file_storage_root,
        runtime_secret_box
        if runtime_secret_box is not None
        else SecretBox(loaded.config_encryption_key.get_secret_value()),
        runtime_platform_db_url
        if runtime_platform_db_url is not None
        else loaded.platform_database_url.get_secret_value(),
        loaded,
    )


# 仅租户维护可重试（与公告发布任务同一退避口径）：维护期间无法写租户库，重入时从任意进行中状态重新取数计算；
# 重试用尽或其他异常终止后，批次由下次发起计算时按队列作业终态回收为失败（runs_service._reclaim_interrupted_batch）。
_ASSESSMENT_RUN_RETRY = TaskRetryPolicy(
    max_retries=3,
    exponential_wait_seconds=10,
    retry_exceptions=(TenantTaskMaintenanceError,),
)


@register_task(
    name=ASSESSMENT_RUN_EXECUTE_CONTRACT.name,
    payload_models=ASSESSMENT_RUN_EXECUTE_CONTRACT.payload_models,
    retry_policy=_ASSESSMENT_RUN_RETRY,
    queue=ASSESSMENT_RUN_EXECUTE_CONTRACT.queue,
    pass_context=True,
)
async def run_assessment_monthly_calculation_task(
    context: JobContext,
    payload: AssessmentRunExecutePayload,
) -> bool:
    """执行月度考核正式计算流水线（取数 -> Parquet 快照 -> 五维校验 -> 公式引擎计算 -> 通知/审计）。"""
    runtime = get_current_task_runtime()
    if runtime is None:
        raise RuntimeError("月度考核计算任务运行上下文未初始化")

    storage_root, secret_box, platform_db_url, loaded_settings = _resolve_runtime_settings(
        runtime.file_storage_root,
        runtime.secret_box,
        runtime.platform_database_url,
    )

    business_op_id = None
    if context.job.id is not None:
        async with runtime.platform_session_factory() as p_sess:
            business_op_id = (
                await p_sess.execute(
                    select(TaskDispatch.business_op_id).where(TaskDispatch.procrastinate_job_id == context.job.id)
                )
            ).scalar_one_or_none()

    try:
        return await assessments_service.execute_assessment_run_task(
            platform_session_factory=runtime.platform_session_factory,
            payload=payload,
            storage_root=storage_root,
            secret_box=secret_box,
            settings=loaded_settings,
            platform_database_url=platform_db_url,
            engine_pool=runtime.engine_pool,
            business_op_id=business_op_id,
        )
    except assessments_service.AssessmentRunBusinessFailedError as exc:
        raise TaskNonRetryableError(str(exc)) from None
    except TenantTaskMaintenanceError, TenantTaskUnavailableError:
        raise
    except AppError as exc:
        if exc.code in {ErrorCode.TENANT_MAINTENANCE, ErrorCode.TENANT_UNAVAILABLE}:
            raise _translate_tenant_access_error(exc) from None
        raise


__all__ = ["ASSESSMENT_RUN_EXECUTE_TASK_NAME", "run_assessment_monthly_calculation_task"]
