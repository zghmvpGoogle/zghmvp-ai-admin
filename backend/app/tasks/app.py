"""Procrastinate 异步应用装配：使用异步 PsycopgConnector 连接平台库并绑定已登记任务。"""

import importlib
import logging
from collections.abc import Iterable

import procrastinate
from procrastinate import PsycopgConnector
from procrastinate.job_context import JobContext
from sqlalchemy.engine import make_url

from app.core.config_registry import WORKER_CONCURRENCY_KEY, get_config_value
from app.tasks.registry import (
    DEFAULT_QUEUE,
    DEFAULT_TASK_REGISTRY,
    PlatformRetryStrategy,
    RegisteredTask,
    TaskNonRetryableError,
    TaskRegistry,
)

logger = logging.getLogger(__name__)

# 由 worker 入口显式导入的任务模块清单（后续切片新增任务模块时追加到此处；app/tasks/__init__.py 不导入它们）
TASK_MODULE_PATHS: tuple[str, ...] = ()


def get_worker_concurrency() -> int:
    """从配置声明读取 worker 默认并发数（禁止硬编码）。"""
    raw = get_config_value(WORKER_CONCURRENCY_KEY)
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        raise RuntimeError(f"配置项 {WORKER_CONCURRENCY_KEY} 必须为正整数")
    return raw


def sqlalchemy_url_to_psycopg_conninfo(database_url: str) -> str:
    """将 SQLAlchemy postgresql+psycopg 地址转换为 psycopg 连接串（绝不写入日志）。"""
    parsed = make_url(database_url)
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


def _bind_single_task(procrastinate_app: procrastinate.App, registered: RegisteredTask) -> None:
    strategy = PlatformRetryStrategy(registered.retry_policy)

    if registered.pass_context:

        async def _context_runner(context: JobContext, **raw_payload: object) -> object:
            try:
                payload = registered.parse_payload(raw_payload)
            except TaskNonRetryableError as exc:
                logger.error("任务参数校验失败（不重试）：%s", exc)
                raise
            return await registered.handler(context, payload)

        _context_runner.__name__ = registered.name.replace(".", "_")
        procrastinate_app.task(
            name=registered.name,
            queue=registered.queue,
            retry=strategy,
            pass_context=True,
            lock=registered.lock,
            lock_mode=registered.lock_mode,
        )(_context_runner)
    else:

        async def _plain_runner(**raw_payload: object) -> object:
            try:
                payload = registered.parse_payload(raw_payload)
            except TaskNonRetryableError as exc:
                logger.error("任务参数校验失败（不重试）：%s", exc)
                raise
            return await registered.handler(payload)

        _plain_runner.__name__ = registered.name.replace(".", "_")
        procrastinate_app.task(
            name=registered.name,
            queue=registered.queue,
            retry=strategy,
            pass_context=False,
            lock=registered.lock,
            lock_mode=registered.lock_mode,
        )(_plain_runner)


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
    if import_paths is not None:
        import_task_modules(import_paths)

    app = procrastinate.App(
        connector=create_psycopg_connector(database_url),
        worker_defaults={
            "queues": [DEFAULT_QUEUE],
            "concurrency": get_worker_concurrency(),
        },
    )
    bind_tasks_to_app(app, registry)
    return app
