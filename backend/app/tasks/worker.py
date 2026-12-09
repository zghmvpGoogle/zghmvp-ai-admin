"""平台任务队列 worker 启动入口与健康探针（uv run python -m app.tasks.worker [healthcheck]）。"""

import argparse
import asyncio
import logging
import math
import os
import signal
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import procrastinate
import procrastinate.worker
import psycopg

from app.auth.policy_runtime import PolicyRuntime
from app.core.config_store import ConfigStore, bind_config_store
from app.core.error_monitoring import bind_error_monitoring_to_config_store
from app.core.logging import configure_logging
from app.core.secret_box import SecretBox, generate_encryption_key
from app.core.settings import AppEnv, Settings, SettingsError, load_settings
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.tasks.app import (
    create_procrastinate_app,
    get_worker_concurrency,
    import_task_modules,
    sqlalchemy_url_to_psycopg_conninfo,
    suppress_procrastinate_logging,
)
from app.tasks.outbox_relay import (
    get_outbox_relay_batch_size,
    get_outbox_relay_interval_seconds,
    run_outbox_relay_loop,
)
from app.tasks.registry import DEFAULT_QUEUE, DEFAULT_TASK_REGISTRY, TaskRegistry
from app.tasks.tenant_context import TaskRuntimeContext, bind_task_runtime
from app.tenancy import (
    PlatformSchemaVersionError,
    TenantEnginePool,
    bind_migration_database_url,
    get_bound_migration_database_url,
    verify_platform_schema_head,
)

logger = logging.getLogger(__name__)

DEFAULT_HEARTBEAT_WINDOW_SECONDS = 30
DEFAULT_FAULT_SHUTDOWN_TIMEOUT_SECONDS = 10.0
_HEALTHCHECK_CONNECT_TIMEOUT_SECONDS = 5
_REQUIRED_PROCRASTINATE_TABLES: tuple[str, ...] = (
    "procrastinate_jobs",
    "procrastinate_workers",
    "procrastinate_events",
    "procrastinate_periodic_defers",
)
_REQUIRED_PROCRASTINATE_FUNCTION_SIGNATURES: tuple[str, ...] = (
    "procrastinate_defer_jobs_v2(procrastinate_job_to_defer_v2[])",
    "procrastinate_fetch_job_v2(character varying[], bigint)",
    "procrastinate_finish_job_v1(bigint, procrastinate_job_status, boolean)",
    "procrastinate_retry_job_v2(bigint, timestamp with time zone, integer, character varying, character varying)",
    "procrastinate_register_worker_v1()",
    "procrastinate_update_heartbeat_v1(bigint)",
)


class WorkerSubsystemError(RuntimeError):
    """Procrastinate worker 或发件箱转交循环任一子循环异常或意外结束时抛出。"""


@dataclass(frozen=True)
class HealthcheckResult:
    """worker 健康探针检查结果。"""

    ok: bool
    message: str
    active_workers: int = 0


async def check_worker_health(
    database_url: str,
    *,
    heartbeat_window_seconds: int = DEFAULT_HEARTBEAT_WINDOW_SECONDS,
) -> HealthcheckResult:
    """核对平台库可连接、Procrastinate 表与核心函数就位且最近窗口内存在活跃 worker 心跳。"""
    if isinstance(heartbeat_window_seconds, bool) or heartbeat_window_seconds < 1:
        raise ValueError("健康检查心跳窗口秒数必须为正整数")

    try:
        conninfo = sqlalchemy_url_to_psycopg_conninfo(database_url)
    except ValueError as exc:
        return HealthcheckResult(ok=False, message=f"健康检查失败：{exc}")

    try:
        conn = await psycopg.AsyncConnection.connect(
            conninfo,
            connect_timeout=_HEALTHCHECK_CONNECT_TIMEOUT_SECONDS,
        )
    except (psycopg.Error, OSError) as exc:
        return HealthcheckResult(
            ok=False,
            message=f"健康检查失败：平台库无法连接（{type(exc).__name__}）",
        )

    try:
        async with conn, conn.cursor() as cursor:
            await cursor.execute(
                "SELECT to_regclass('procrastinate_jobs'), "
                "to_regclass('procrastinate_workers'), "
                "to_regclass('procrastinate_events'), "
                "to_regclass('procrastinate_periodic_defers')"
            )
            schema_row = await cursor.fetchone()
            if schema_row is None:
                return HealthcheckResult(ok=False, message="健康检查失败：无法核对 Procrastinate 队列结构")

            missing_tables = [
                table_name
                for table_name, regclass in zip(_REQUIRED_PROCRASTINATE_TABLES, schema_row, strict=True)
                if regclass is None
            ]
            if missing_tables:
                return HealthcheckResult(
                    ok=False,
                    message=f"健康检查失败：平台库缺少 Procrastinate 队列结构（缺失：{'、'.join(missing_tables)}）",
                )

            await cursor.execute(
                "SELECT sig, "
                "EXISTS (SELECT 1 FROM pg_proc AS p WHERE p.oid = to_regprocedure(sig) AND p.prokind = 'f') "
                "FROM unnest(%s::text[]) AS sig",
                (list(_REQUIRED_PROCRASTINATE_FUNCTION_SIGNATURES),),
            )
            missing_functions = [str(sig) for sig, exists_ok in await cursor.fetchall() if not exists_ok]
            if missing_functions:
                return HealthcheckResult(
                    ok=False,
                    message=f"健康检查失败：平台库缺少 Procrastinate 核心函数（缺失：{'、'.join(missing_functions)}）",
                )

            await cursor.execute(
                "SELECT COUNT(*)::int FROM procrastinate_workers "
                "WHERE last_heartbeat >= NOW() - make_interval(secs => %s)",
                (heartbeat_window_seconds,),
            )
            count_row = await cursor.fetchone()
            active_workers = int(count_row[0]) if count_row is not None else 0
    except psycopg.Error as exc:
        return HealthcheckResult(
            ok=False,
            message=f"健康检查失败：查询平台队列状态异常（{type(exc).__name__}）",
        )

    if active_workers < 1:
        return HealthcheckResult(
            ok=False,
            message=f"健康检查失败：最近 {heartbeat_window_seconds} 秒内无活跃 worker 心跳",
        )

    return HealthcheckResult(
        ok=True,
        active_workers=active_workers,
        message=(
            f"健康检查通过：平台库可连接，Procrastinate 结构就位，"
            f"最近 {heartbeat_window_seconds} 秒内有 {active_workers} 个活跃 worker"
        ),
    )


@dataclass
class _WorkerShutdownHandle:
    """控制 Procrastinate worker 启停与排空超时：正常停机立即停领且无超时排空，仅故障退出施加有限排空上限。"""

    worker: procrastinate.worker.Worker | None = None
    fault_timeout_seconds: float | None = None
    graceful_stop_requested: bool = False

    def bind(self, worker: procrastinate.worker.Worker) -> None:
        self.worker = worker
        if self.fault_timeout_seconds is not None:
            worker.shutdown_graceful_timeout = self.fault_timeout_seconds

    def request_graceful_stop(self) -> None:
        self.graceful_stop_requested = True
        if self.worker is not None:
            self.worker.stop()

    def apply_fault_drain_timeout(self, timeout_seconds: float) -> None:
        self.fault_timeout_seconds = timeout_seconds
        if self.worker is not None:
            self.worker.shutdown_graceful_timeout = timeout_seconds


async def _run_procrastinate_worker(
    proc_app: procrastinate.App,
    *,
    concurrency: int,
    shutdown_handle: _WorkerShutdownHandle | None = None,
) -> None:
    proc_app.perform_import_paths()
    worker = procrastinate.worker.Worker(
        app=proc_app,
        queues=[DEFAULT_QUEUE],
        concurrency=concurrency,
        shutdown_graceful_timeout=None,
        install_signal_handlers=False,
    )
    if shutdown_handle is not None:
        if shutdown_handle.graceful_stop_requested:
            return
        shutdown_handle.bind(worker)
    await worker.run()


async def _cancel_and_await(task: asyncio.Task[object]) -> None:
    if not task.done():
        task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    except Exception as exc:
        logger.warning(
            "停止 worker 其余子循环时捕获次生异常",
            extra={"queue": DEFAULT_QUEUE, "exception_type": type(exc).__qualname__, "status": "stopping"},
        )


async def run_worker_async(
    settings: Settings,
    *,
    registry: TaskRegistry = DEFAULT_TASK_REGISTRY,
    concurrency: int | None = None,
    relay_interval_seconds: float | None = None,
    relay_batch_size: int | None = None,
    fault_shutdown_timeout: float = DEFAULT_FAULT_SHUTDOWN_TIMEOUT_SECONDS,
    install_signal_handlers: bool = True,
) -> None:
    """校验平台库版本后，并发运行 Procrastinate worker 与发件箱转交循环。

    - 平台库 Alembic 版本不等于代码 head 时拒绝启动（抛出 PlatformSchemaVersionError）；
    - 收到 SIGINT / SIGTERM 时停止领取新作业、允许已领取的在途异步作业完整执行完毕并注销 worker，返回退出码 0；
    - 任一子循环异常或意外退出时仅在故障路径施加有限排空超时 fault_shutdown_timeout，超时强制取消在途作业、
      注销 worker、释放连接池并抛出 WorkerSubsystemError（进程非 0 退出）。
    """
    if (
        isinstance(fault_shutdown_timeout, bool)
        or not isinstance(fault_shutdown_timeout, (int, float))
        or not math.isfinite(fault_shutdown_timeout)
        or fault_shutdown_timeout <= 0
    ):
        raise ValueError("worker 故障停机排空超时 fault_shutdown_timeout 必须为有限正数")
    effective_fault_shutdown_timeout = float(fault_shutdown_timeout)

    db_url = settings.platform_database_url.get_secret_value()
    platform_engine = create_platform_engine(db_url)
    engine_pool = TenantEnginePool()
    installed_signals: list[signal.Signals] = []
    loop = asyncio.get_running_loop()
    unsubscribe_monitoring = None

    try:
        await verify_platform_schema_head(platform_engine)
        secret_box = SecretBox(settings.config_encryption_key.get_secret_value())
        config_store = ConfigStore(
            platform_engine=platform_engine,
            secret_box=secret_box,
            engine_pool=engine_pool,
        )
        await config_store.load_platform_snapshot()
        unsubscribe_monitoring = bind_error_monitoring_to_config_store(
            config_store,
            environment=settings.app_env.value,
            release=settings.app_release,
        )

        with bind_config_store(config_store):
            effective_concurrency = get_worker_concurrency() if concurrency is None else concurrency
            if isinstance(effective_concurrency, bool) or effective_concurrency < 1:
                raise ValueError("worker 并发任务数必须为正整数")

            effective_interval = (
                float(get_outbox_relay_interval_seconds()) if relay_interval_seconds is None else relay_interval_seconds
            )
            if (
                isinstance(effective_interval, bool)
                or not isinstance(effective_interval, (int, float))
                or not math.isfinite(effective_interval)
                or effective_interval <= 0
            ):
                raise ValueError("发件箱转交轮询间隔必须为有限正数")

            effective_batch_size = get_outbox_relay_batch_size() if relay_batch_size is None else relay_batch_size
            if (
                isinstance(effective_batch_size, bool)
                or not isinstance(effective_batch_size, int)
                or effective_batch_size < 1
            ):
                raise ValueError("发件箱转交单批大小必须为正整数")

            platform_session_factory = create_platform_session_factory(platform_engine)

            suppress_procrastinate_logging()
            import_task_modules()
            proc_app = create_procrastinate_app(db_url, registry=registry)

            stop_event = asyncio.Event()
            shutdown_handle = _WorkerShutdownHandle()
            if install_signal_handlers:

                def _request_stop() -> None:
                    if not stop_event.is_set():
                        logger.info(
                            "收到停止信号，正在优雅关闭 worker 与发件箱转交循环",
                            extra={"queue": DEFAULT_QUEUE, "status": "stopping"},
                        )
                        # 第一时间通知 Procrastinate worker 停止领取新作业，不等待 relay 清理完成
                        shutdown_handle.request_graceful_stop()
                        stop_event.set()

                for sig in (signal.SIGINT, signal.SIGTERM):
                    try:
                        loop.add_signal_handler(sig, _request_stop)
                    except NotImplementedError, RuntimeError:
                        continue
                    installed_signals.append(sig)

            logger.info(
                "正在启动平台任务队列 worker 与发件箱转交循环",
                extra={"queue": DEFAULT_QUEUE, "status": "starting"},
            )
            runtime_ctx = TaskRuntimeContext(
                platform_session_factory=platform_session_factory,
                engine_pool=engine_pool,
                file_storage_root=settings.file_storage_root,
                platform_database_url=settings.platform_database_url.get_secret_value(),
                migration_database_url=(
                    settings.migration_database_url.get_secret_value()
                    if settings.migration_database_url is not None
                    else None
                ),
                backup_root=settings.backup_root,
                secret_box=secret_box,
                app_env=settings.app_env,
            )
            policy_runtime = PolicyRuntime(
                platform_engine=platform_engine,
                engine_pool=engine_pool,
            )
            config_store.register_on_listener(policy_runtime.listener)
            with (
                bind_migration_database_url(runtime_ctx.migration_database_url),
                bind_task_runtime(runtime_ctx),
            ):
                async with (
                    policy_runtime.running(),
                    proc_app.open_async(),
                ):
                    worker_task: asyncio.Task[object] = asyncio.create_task(
                        _run_procrastinate_worker(
                            proc_app,
                            concurrency=effective_concurrency,
                            shutdown_handle=shutdown_handle,
                        ),
                        name="procrastinate-worker",
                    )
                    relay_task: asyncio.Task[object] = asyncio.create_task(
                        run_outbox_relay_loop(
                            platform_session_factory,
                            registry=registry,
                            engine_pool=engine_pool,
                            interval_seconds=effective_interval,
                            batch_size=effective_batch_size,
                            stop_event=stop_event,
                        ),
                        name="outbox-relay",
                    )
                    stop_task: asyncio.Task[object] = asyncio.create_task(
                        stop_event.wait(),
                        name="worker-stop-signal",
                    )

                    try:
                        done, _pending = await asyncio.wait(
                            {worker_task, relay_task, stop_task},
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                    except BaseException:
                        await _cancel_and_await(stop_task)
                        await _cancel_and_await(relay_task)
                        await _cancel_and_await(worker_task)
                        raise

                    await _cancel_and_await(stop_task)

                    if stop_event.is_set():
                        shutdown_handle.request_graceful_stop()
                        await _cancel_and_await(relay_task)
                        await _cancel_and_await(worker_task)
                        return

                    failed_task = worker_task if worker_task in done else relay_task
                    failed_name = "Procrastinate worker" if failed_task is worker_task else "发件箱转交循环"
                    other_task = relay_task if failed_task is worker_task else worker_task
                    if other_task is worker_task:
                        shutdown_handle.apply_fault_drain_timeout(effective_fault_shutdown_timeout)
                    await _cancel_and_await(other_task)

                    failed_exc = None if failed_task.cancelled() else failed_task.exception()
                    if failed_exc is not None:
                        logger.error(
                            f"{failed_name} 异常退出，正在终止 worker 进程",
                            extra={
                                "queue": DEFAULT_QUEUE,
                                "exception_type": type(failed_exc).__qualname__,
                                "status": "failed",
                            },
                        )
                        raise WorkerSubsystemError(
                            f"{failed_name} 异常退出（{type(failed_exc).__name__}），worker 进程非正常终止"
                        ) from failed_exc

                    logger.error(
                        f"{failed_name} 意外结束，正在终止 worker 进程",
                        extra={"queue": DEFAULT_QUEUE, "status": "failed"},
                    )
                    raise WorkerSubsystemError(f"{failed_name} 意外结束，worker 进程非正常终止")
    finally:
        if unsubscribe_monitoring is not None:
            unsubscribe_monitoring()
        for sig in installed_signals:
            loop.remove_signal_handler(sig)
        try:
            await engine_pool.dispose_all()
        finally:
            await platform_engine.dispose()


async def drain_queued_tasks_once(
    database_url: str,
    *,
    registry: TaskRegistry = DEFAULT_TASK_REGISTRY,
    concurrency: int | None = None,
    file_storage_root: Path | None = None,
    migration_database_url: str | None = None,
    backup_root: Path | None = None,
    secret_box: SecretBox | None = None,
    app_env: AppEnv | None = None,
) -> None:
    """校验平台库版本后，通过 Procrastinate 官方 run_worker_async(wait=False) 同步消费当前队列中的全部任务。"""
    platform_engine = create_platform_engine(database_url)
    engine_pool = TenantEnginePool()
    try:
        await verify_platform_schema_head(platform_engine)
        raw_enc_key = os.environ.get("CONFIG_ENCRYPTION_KEY", "").strip() or generate_encryption_key()
        resolved_secret_box = secret_box if secret_box is not None else SecretBox(raw_enc_key)
        resolved_app_env = app_env if app_env is not None else AppEnv(os.environ.get("APP_ENV", AppEnv.TEST.value))
        config_store = ConfigStore(
            platform_engine=platform_engine,
            secret_box=resolved_secret_box,
            engine_pool=engine_pool,
        )
        await config_store.load_platform_snapshot()
        with bind_config_store(config_store):
            effective_concurrency = get_worker_concurrency() if concurrency is None else concurrency
            if isinstance(effective_concurrency, bool) or effective_concurrency < 1:
                raise ValueError("worker 并发任务数必须为正整数")

            platform_session_factory = create_platform_session_factory(platform_engine)

            suppress_procrastinate_logging()
            import_task_modules()
            proc_app = create_procrastinate_app(database_url, registry=registry)

            bound_mig = get_bound_migration_database_url()
            effective_mig_url = (
                migration_database_url
                if migration_database_url is not None
                else (bound_mig.render_as_string(hide_password=False) if bound_mig is not None else None)
            )
            runtime_ctx = TaskRuntimeContext(
                platform_session_factory=platform_session_factory,
                engine_pool=engine_pool,
                file_storage_root=file_storage_root,
                platform_database_url=database_url,
                migration_database_url=effective_mig_url,
                backup_root=backup_root,
                secret_box=resolved_secret_box,
                app_env=resolved_app_env,
            )
            with (
                bind_migration_database_url(effective_mig_url),
                bind_task_runtime(runtime_ctx),
            ):
                async with proc_app.open_async():
                    await proc_app.run_worker_async(
                        queues=[DEFAULT_QUEUE],
                        concurrency=effective_concurrency,
                        wait=False,
                        install_signal_handlers=False,
                    )
    finally:
        try:
            await engine_pool.dispose_all()
        finally:
            await platform_engine.dispose()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.tasks.worker",
        description="平台任务队列 Procrastinate worker 启动与健康检查入口",
    )
    subparsers = parser.add_subparsers(dest="command")
    subparsers.add_parser("healthcheck", help="核对平台库可连接、Procrastinate 结构就位且最近 30 秒内有活跃心跳")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(list(argv) if argv is not None else None)
    try:
        settings = load_settings()
    except SettingsError as exc:
        print(f"启动配置错误：{exc}", file=sys.stderr)
        return 1

    if args.command == "healthcheck":
        result = asyncio.run(check_worker_health(settings.platform_database_url.get_secret_value()))
        stream = sys.stdout if result.ok else sys.stderr
        print(result.message, file=stream)
        return 0 if result.ok else 1

    configure_logging()
    suppress_procrastinate_logging()
    try:
        asyncio.run(run_worker_async(settings))
    except KeyboardInterrupt:
        return 0
    except (PlatformSchemaVersionError, WorkerSubsystemError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except Exception as exc:
        logger.error(
            "worker 启动或运行失败",
            extra={"queue": DEFAULT_QUEUE, "exception_type": type(exc).__qualname__, "status": "failed"},
        )
        print(f"worker 启动或运行失败（{type(exc).__name__}），请检查服务日志", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
