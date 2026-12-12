"""Procrastinate 异步应用装配：使用异步 PsycopgConnector 连接平台库并绑定已登记任务。"""

import importlib
import logging
from collections.abc import Iterable
from uuid import UUID

import procrastinate
from procrastinate import PsycopgConnector
from procrastinate.job_context import JobContext
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

from app.core.config_registry import WORKER_CONCURRENCY_KEY
from app.core.config_store import get_config_value
from app.tasks.registry import (
    DEFAULT_QUEUE,
    DEFAULT_TASK_REGISTRY,
    InvalidTaskPayloadError,
    PlatformRetryStrategy,
    RegisteredTask,
    TaskNonRetryableError,
    TaskReconciliationRequired,
    TaskRegistry,
    UnregisteredPayloadVersionError,
)
from app.tasks.task_center import (
    SAFE_TECHNICAL_FAILURE_MESSAGE,
    find_task_kind_descriptor,
    mark_failed_by_job_id,
    mark_running_by_job_id,
    mark_succeeded_by_job_id,
)
from app.tasks.tenant_context import get_current_task_runtime, resolve_controlled_failure_reason

logger = logging.getLogger(__name__)

# 由 worker 入口显式导入的任务模块清单（后续新增任务模块时追加到此处；app/tasks/__init__.py 不导入它们）
TASK_MODULE_PATHS: tuple[str, ...] = (
    "app.tasks.tenant_provisioning",
    "app.tasks.exports",
    "app.tasks.retention",
    "app.tasks.announcements_publish",
    "app.tasks.ai_maintenance",
    "app.tasks.ops",
    "app.tasks.access_reviews",
    "app.tasks.assessments_extract",
    "app.tasks.assessments_run",
)


def suppress_procrastinate_logging() -> None:
    """拦截 Procrastinate 内部 logger，禁止输出含 job.call_string（原始载荷）与任务返回值的日志。"""
    proc_logger = logging.getLogger("procrastinate")
    proc_logger.handlers.clear()
    # 挂载 NullHandler 且关闭 propagate，既阻止向根日志传播，又避免 ERROR 触发 Python lastResort 打到 stderr
    proc_logger.addHandler(logging.NullHandler())
    proc_logger.propagate = False


suppress_procrastinate_logging()


def get_worker_concurrency() -> int:
    """从配置声明读取 worker 默认并发数（禁止硬编码）。"""
    raw = get_config_value(WORKER_CONCURRENCY_KEY)
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        raise RuntimeError(f"配置项 {WORKER_CONCURRENCY_KEY} 必须为正整数")
    return raw


def sqlalchemy_url_to_psycopg_conninfo(database_url: str) -> str:
    """将 SQLAlchemy postgresql+psycopg 地址转换为 psycopg 连接串（异常信息绝不包含原始 URL）。"""
    try:
        parsed = make_url(database_url)
    except ArgumentError, ValueError:
        raise ValueError("平台库连接地址格式无效") from None
    if parsed.drivername not in {"postgresql+psycopg", "postgresql"} or not parsed.database:
        raise ValueError("平台库连接地址必须为有效的 postgresql+psycopg 或 postgresql 连接串并包含数据库名")
    return parsed.set(drivername="postgresql").render_as_string(hide_password=False)


def create_psycopg_connector(database_url: str) -> PsycopgConnector:
    """创建连接平台库的 Procrastinate 异步 PsycopgConnector。"""
    return PsycopgConnector(conninfo=sqlalchemy_url_to_psycopg_conninfo(database_url))


def import_task_modules(module_paths: Iterable[str] = TASK_MODULE_PATHS) -> None:
    """按显式清单导入任务模块，使各模块内的任务完成登记。"""
    for module_path in module_paths:
        importlib.import_module(module_path)


async def _sync_task_center_running(job_id: int | None) -> None:
    if job_id is None:
        return
    runtime = get_current_task_runtime()
    if runtime is None:
        return
    try:
        async with runtime.platform_session_factory() as p_sess, p_sess.begin():
            await mark_running_by_job_id(p_sess, procrastinate_job_id=job_id)
    except Exception as exc:
        logger.warning(
            "更新任务中心 running 状态失败",
            extra={"job_id": job_id, "error_type": type(exc).__name__},
        )


async def _sync_task_center_succeeded(job_id: int | None) -> None:
    if job_id is None:
        return
    runtime = get_current_task_runtime()
    if runtime is None:
        return
    try:
        async with runtime.platform_session_factory() as p_sess, p_sess.begin():
            await mark_succeeded_by_job_id(p_sess, procrastinate_job_id=job_id)
    except Exception as exc:
        logger.warning(
            "更新任务中心 succeeded 状态失败",
            extra={"job_id": job_id, "error_type": type(exc).__name__},
        )


async def _sync_task_center_failed(job_id: int | None, *, error_message: str, retryable: bool) -> None:
    if job_id is None:
        return
    runtime = get_current_task_runtime()
    if runtime is None:
        return
    try:
        async with runtime.platform_session_factory() as p_sess, p_sess.begin():
            await mark_failed_by_job_id(
                p_sess,
                procrastinate_job_id=job_id,
                error_message=error_message,
                retryable=retryable,
            )
    except Exception as exc:
        logger.warning(
            "更新任务中心 failed 状态失败",
            extra={"job_id": job_id, "error_type": type(exc).__name__},
        )


def _bind_single_task(procrastinate_app: procrastinate.App, registered: RegisteredTask) -> None:
    strategy = PlatformRetryStrategy(registered.retry_policy)

    async def _runner(context: JobContext, /, **raw_payload: object) -> object:
        job = context.job
        base_extra: dict[str, object] = {
            "job_id": job.id,
            "task_name": registered.name,
            "queue": job.queue,
            "attempts": job.attempts + 1,
        }
        logger.info("开始执行任务", extra={**base_extra, "status": "doing"})
        await _sync_task_center_running(job.id)
        try:
            payload = registered.parse_payload(raw_payload)
            payload_tenant_id = getattr(payload, "tenant_id", None)
            if isinstance(payload_tenant_id, UUID):
                base_extra["tenant_id"] = str(payload_tenant_id)
            if registered.pass_context:
                result = await registered.handler(context, payload)
            else:
                result = await registered.handler(payload)
        except UnregisteredPayloadVersionError as exc:
            logger.error(
                "任务参数结构版本未登记或非法，已终止且不重试",
                extra={
                    **base_extra,
                    "status": "failed",
                    "exception_type": type(exc).__qualname__,
                },
            )
            await _sync_task_center_failed(job.id, error_message="任务参数版本不受支持", retryable=False)
            raise
        except InvalidTaskPayloadError as exc:
            logger.error(
                "任务参数校验失败，已终止且不重试",
                extra={
                    **base_extra,
                    "status": "failed",
                    "exception_type": type(exc).__qualname__,
                },
            )
            await _sync_task_center_failed(job.id, error_message="任务参数校验未通过", retryable=False)
            raise
        except TaskReconciliationRequired as exc:
            logger.warning(
                "任务执行异常，等待按业务记录核对终态",
                extra={**base_extra, "exception_type": type(exc.__cause__).__name__},
            )
            raise
        except TaskNonRetryableError as exc:
            failure_reason = resolve_controlled_failure_reason(exc, will_retry=False)
            extra: dict[str, object] = {
                **base_extra,
                "status": "failed",
                "exception_type": type(exc).__qualname__,
            }
            if failure_reason is not None:
                extra["failure_reason"] = failure_reason
            logger.error(
                f"租户任务命中不可重试错误，已终止：{failure_reason}"
                if failure_reason is not None
                else "任务命中不可重试错误，已终止且不重试",
                extra=extra,
            )
            await _sync_task_center_failed(
                job.id,
                error_message=failure_reason or "任务前置条件不满足，已终止执行",
                retryable=False,
            )
            raise
        except Exception as exc:
            will_retry = strategy.get_retry_decision(exception=exc, job=job) is not None
            failure_reason = resolve_controlled_failure_reason(exc, will_retry=will_retry)
            if will_retry:
                retry_extra: dict[str, object] = {
                    **base_extra,
                    "status": "retrying",
                    "exception_type": type(exc).__qualname__,
                }
                if failure_reason is not None:
                    retry_extra["failure_reason"] = failure_reason
                logger.warning(
                    f"租户任务暂无法执行，将按声明重试：{failure_reason}"
                    if failure_reason is not None
                    else "任务执行异常，将按声明重试",
                    extra=retry_extra,
                )
            else:
                failed_extra: dict[str, object] = {
                    **base_extra,
                    "status": "failed",
                    "exception_type": type(exc).__qualname__,
                }
                if failure_reason is not None:
                    failed_extra["failure_reason"] = failure_reason
                logger.error(
                    f"租户任务执行失败：{failure_reason}"
                    if failure_reason is not None
                    else "任务执行失败（重试已用尽或禁止重试）",
                    extra=failed_extra,
                )
                kind_descriptor = find_task_kind_descriptor(registered.name)
                can_manual_retry = kind_descriptor is not None and kind_descriptor.retry_operation is not None
                await _sync_task_center_failed(
                    job.id,
                    error_message=failure_reason or SAFE_TECHNICAL_FAILURE_MESSAGE,
                    retryable=can_manual_retry,
                )
            raise

        await _sync_task_center_succeeded(job.id)
        logger.info("任务执行成功", extra={**base_extra, "status": "succeeded"})
        return result

    _runner.__name__ = registered.name.replace(".", "_")
    bound_task = procrastinate_app.task(
        name=registered.name,
        queue=registered.queue,
        retry=strategy,
        pass_context=True,
        lock=registered.lock,
        lock_mode=registered.lock_mode,
    )(_runner)
    if registered.periodic_cron is not None:
        procrastinate_app.periodic(
            cron=registered.periodic_cron,
            tzinfo=registered.periodic_tz,
            task_kwargs={"payload_version": 1},
        )(bound_task)


def bind_tasks_to_app(procrastinate_app: procrastinate.App, registry: TaskRegistry) -> None:
    """将登记表中的全部任务绑定到 Procrastinate 应用实例。"""
    for registered in registry.list_tasks():
        _bind_single_task(procrastinate_app, registered)


def create_procrastinate_app(
    database_url: str,
    *,
    registry: TaskRegistry = DEFAULT_TASK_REGISTRY,
    import_paths: Iterable[str] | None = None,
) -> procrastinate.App:
    """创建已绑定平台库连接器与已登记任务的 Procrastinate 异步应用。"""
    suppress_procrastinate_logging()
    if import_paths is not None:
        import_task_modules(import_paths)

    app = procrastinate.App(
        connector=create_psycopg_connector(database_url),
        worker_defaults={
            "queues": [DEFAULT_QUEUE],
            "concurrency": get_worker_concurrency(),
        },
    )
    from app.tasks.scheduler import TenantJobManager

    app.job_manager = TenantJobManager(app.connector)
    bind_tasks_to_app(app, registry)
    return app
