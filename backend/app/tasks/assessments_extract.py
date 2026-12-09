"""考核方案 AI 结构化公式提取任务薄封装：解析运行上下文并委托 app.modules.assessments.service 执行。"""

from pathlib import Path

from procrastinate.job_context import JobContext
from sqlalchemy import select

from app.core.errors import AppError, ErrorCode
from app.core.secret_box import SecretBox
from app.core.settings import AppEnv, Settings, load_settings
from app.db.platform.task_dispatches import TaskDispatch
from app.modules.assessments import service as assessments_service
from app.modules.assessments.schemas import (
    ASSESSMENT_EXTRACT_FORMULA_TASK_NAME,
    AssessmentExtractFormulaPayload,
)
from app.tasks.contracts import ASSESSMENT_EXTRACT_FORMULA_CONTRACT
from app.tasks.registry import NO_RETRY, register_task
from app.tasks.tenant_context import (
    TenantTaskMaintenanceError,
    TenantTaskUnavailableError,
    _translate_tenant_access_error,
    get_current_task_runtime,
)


def _resolve_runtime_settings(
    runtime_root: Path | None,
    runtime_secret_box: SecretBox | None,
    runtime_app_env: AppEnv | None,
) -> tuple[Path, SecretBox, AppEnv, Settings | None]:
    if runtime_root is not None and runtime_secret_box is not None and runtime_app_env is not None:
        return runtime_root, runtime_secret_box, runtime_app_env, None
    loaded = load_settings()
    return (
        runtime_root if runtime_root is not None else loaded.file_storage_root,
        runtime_secret_box
        if runtime_secret_box is not None
        else SecretBox(loaded.config_encryption_key.get_secret_value()),
        runtime_app_env if runtime_app_env is not None else loaded.app_env,
        loaded,
    )


@register_task(
    name=ASSESSMENT_EXTRACT_FORMULA_CONTRACT.name,
    payload_models=ASSESSMENT_EXTRACT_FORMULA_CONTRACT.payload_models,
    retry_policy=NO_RETRY,
    queue=ASSESSMENT_EXTRACT_FORMULA_CONTRACT.queue,
    pass_context=True,
)
async def run_assessment_extract_formula_task(
    context: JobContext,
    payload: AssessmentExtractFormulaPayload,
) -> bool:
    """执行考核方案 AI 结构化公式提取任务（含外发脱敏、原文出处校验与任务中心 SSE 进度推送）。"""
    runtime = get_current_task_runtime()
    if runtime is None:
        raise RuntimeError("考核方案提取任务运行上下文未初始化")

    storage_root, secret_box, app_env, loaded_settings = _resolve_runtime_settings(
        runtime.file_storage_root,
        runtime.secret_box,
        runtime.app_env,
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
        return await assessments_service.execute_extract_formula_task(
            platform_session_factory=runtime.platform_session_factory,
            payload=payload,
            storage_root=storage_root,
            secret_box=secret_box,
            app_env=app_env,
            settings=loaded_settings,
            engine_pool=runtime.engine_pool,
            business_op_id=business_op_id,
        )
    except TenantTaskMaintenanceError, TenantTaskUnavailableError:
        raise
    except AppError as exc:
        if exc.code in {ErrorCode.TENANT_MAINTENANCE, ErrorCode.TENANT_UNAVAILABLE}:
            raise _translate_tenant_access_error(exc) from None
        raise


__all__ = ["ASSESSMENT_EXTRACT_FORMULA_TASK_NAME", "run_assessment_extract_formula_task"]
