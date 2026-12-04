"""平台任务队列 worker 启动入口与健康探针（uv run python -m app.tasks.worker [healthcheck]）。"""

import argparse
import asyncio
import logging
import sys
from collections.abc import Sequence
from dataclasses import dataclass

import psycopg

from app.core.logging import configure_logging
from app.core.settings import Settings, SettingsError, load_settings
from app.tasks.app import (
    create_procrastinate_app,
    get_worker_concurrency,
    import_task_modules,
    sqlalchemy_url_to_psycopg_conninfo,
    suppress_procrastinate_logging,
)
from app.tasks.registry import DEFAULT_QUEUE

logger = logging.getLogger(__name__)

DEFAULT_HEARTBEAT_WINDOW_SECONDS = 30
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


async def run_worker_async(settings: Settings, *, concurrency: int | None = None) -> None:
    """以异步方式启动 Procrastinate worker（发件箱转交循环由 S2-T6 接入）。"""
    effective_concurrency = get_worker_concurrency() if concurrency is None else concurrency
    if isinstance(effective_concurrency, bool) or effective_concurrency < 1:
        raise ValueError("worker 并发任务数必须为正整数")

    suppress_procrastinate_logging()
    import_task_modules()
    proc_app = create_procrastinate_app(settings.platform_database_url.get_secret_value())
    logger.info(
        "正在启动平台任务队列 worker",
        extra={"queue": DEFAULT_QUEUE, "status": "starting"},
    )
    async with proc_app.open_async():
        await proc_app.run_worker_async(
            queues=[DEFAULT_QUEUE],
            concurrency=effective_concurrency,
        )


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
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
