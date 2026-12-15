"""分析定时与数据更新触发调度 Procrastinate 薄任务封装（P3-03 / #350）。

遵循分层架构约束（R4b）：任务层仅经业务模块门面 `app.modules.analysis.service` 调用服务层编排函数，
不直接操作业务表或导入分析模块内部子文件。
"""

from collections.abc import Awaitable, Callable
from typing import Protocol
from uuid import UUID

from pydantic import Field, SecretStr
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import AppError, ErrorCode
from app.core.secret_box import SecretBox, generate_encryption_key
from app.core.settings import AppEnv, Settings, SettingsError, load_settings
from app.modules.analysis import service as analysis_service
from app.tasks.registry import (
    DEFAULT_QUEUE,
    TaskNonRetryableError,
    TaskRetryPolicy,
    TenantTaskPayload,
    register_task,
)
from app.tasks.task_center import TaskKindDescriptor, TaskVisibility, TaskWorkspace, register_task_kind
from app.tasks.tenant_context import (
    TaskRuntimeContext,
    TenantTaskMaintenanceError,
    TenantTaskUnavailableError,
    _translate_tenant_access_error,
    get_current_task_runtime,
)
from app.tenancy import TenantEnginePool

ANALYSIS_SCHEDULE_TASK_NAME = "analysis.run_schedule"

register_task_kind(
    TaskKindDescriptor(
        kind=ANALYSIS_SCHEDULE_TASK_NAME,
        kind_label="分析定时与触发调度",
        workspace=TaskWorkspace.TENANT,
        default_visibility=TaskVisibility.LISTED,
        progress_total_known=False,
    )
)


class AnalysisScheduleTaskPayload(TenantTaskPayload):
    """分析定时与触发调度异步执行任务载荷（v1，与 analysis 模块同构）。"""

    schedule_id: UUID = Field(description="调度定义编号")
    run_id: UUID = Field(description="调度运行台账编号")


class _ScheduleRunResultLike(Protocol):
    status: object


type _QueuedScheduleExecutor = Callable[
    ...,
    Awaitable[_ScheduleRunResultLike | None],
]


def _resolve_runtime_settings_and_box(runtime: TaskRuntimeContext) -> tuple[Settings, SecretBox]:
    """解析任务执行所需的 Settings 与 SecretBox（优先使用当前任务上下文注入项）。"""
    try:
        base_settings = load_settings()
    except SettingsError:
        if (
            runtime.app_env is not AppEnv.TEST
            or runtime.file_storage_root is None
            or runtime.secret_box is None
            or not runtime.platform_database_url
        ):
            raise
        base_settings = Settings(
            platform_database_url=SecretStr(runtime.platform_database_url),
            token_signing_key=SecretStr("x" * 32),
            config_encryption_key=SecretStr(generate_encryption_key()),
            app_env=AppEnv.TEST,
            file_storage_root=runtime.file_storage_root,
        )

    effective_settings = (
        base_settings.model_copy(update={"file_storage_root": runtime.file_storage_root})
        if runtime.file_storage_root is not None
        else base_settings
    )
    box = runtime.secret_box or SecretBox(effective_settings.config_encryption_key.get_secret_value())
    return effective_settings, box


def _resolve_schedule_executor() -> _QueuedScheduleExecutor:
    executor = getattr(analysis_service, "execute_queued_schedule_run", None)
    if not callable(executor):
        raise RuntimeError("分析调度执行入口 execute_queued_schedule_run 尚未在 app.modules.analysis.service 中挂载")
    return executor


@register_task(
    name=ANALYSIS_SCHEDULE_TASK_NAME,
    payload_models={1: AnalysisScheduleTaskPayload},
    retry_policy=TaskRetryPolicy(max_retries=3, exponential_wait_seconds=10),
    queue=DEFAULT_QUEUE,
)
async def run_analysis_schedule_task(payload: AnalysisScheduleTaskPayload) -> str:
    """在租户会话内幂等执行已入队的分析定时/触发调度运行（含实时撤权复核与自动报告人工门禁）。"""
    runtime = get_current_task_runtime()
    if runtime is None:
        raise RuntimeError("分析调度任务运行上下文未初始化")

    settings, box = _resolve_runtime_settings_and_box(runtime)
    executor = _resolve_schedule_executor()
    platform_factory: async_sessionmaker[AsyncSession] = runtime.platform_session_factory
    engine_pool: TenantEnginePool | None = runtime.engine_pool

    try:
        result = await executor(
            platform_factory,
            tenant_id=payload.tenant_id,
            schedule_id=payload.schedule_id,
            run_id=payload.run_id,
            box=box,
            settings=settings,
            engine_pool=engine_pool,
        )
    except TenantTaskMaintenanceError, TenantTaskUnavailableError, TaskNonRetryableError:
        raise
    except AppError as exc:
        if exc.code is ErrorCode.VALIDATION_FAILED and (exc.detail or {}).get("reason") == (
            "schedule_temp_excel_forbidden"
        ):
            raise TaskNonRetryableError("调度目标包含未持久化临时表格，禁止后台执行") from None
        raise _translate_tenant_access_error(exc) from None

    if result is None:
        return "not_found"
    return str(result.status)


__all__ = [
    "ANALYSIS_SCHEDULE_TASK_NAME",
    "AnalysisScheduleTaskPayload",
    "run_analysis_schedule_task",
]
