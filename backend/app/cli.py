"""服务器运维命令薄入口（与 app.main 同级）：仅解析参数并调用服务层，不直接操作数据表。"""

import argparse
import asyncio
import logging
import os
import pwd
import socket
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Final, NoReturn, TextIO
from uuid import UUID

from alembic.config import Config

from app.core.config_store import ConfigStore, bind_config_store
from app.core.errors import AppError
from app.core.logging import configure_logging
from app.core.secret_box import SecretBox
from app.core.settings import AUTO_ENV_FILE, Settings, SettingsError, load_settings
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.modules.approvals.service import approve_by_cli
from app.modules.audit.service import run_retention_cli
from app.modules.platform.service import create_platform_admin, reset_platform_admin_password_cli
from app.tenancy.cli import register_tenants_subcommands, run_tenants_migrate_cli

logger = logging.getLogger(__name__)


_ALLOWED_OPTION_NAMES: Final[tuple[str, ...]] = (
    "--username",
    "--display-name",
    "--email",
    "--account",
    "--operator",
    "--reason",
    "--tenant",
    "--platform",
)
_ALLOWED_REQUIRED_LABELS: Final[frozenset[str]] = frozenset({"命令", "子命令", "approval_id", *_ALLOWED_OPTION_NAMES})


class _CliArgumentError(Exception):
    """命令行参数解析错误（统一转为中文提示与退出码 2）。"""


def _translate_argparse_error(message: str) -> str:
    """将 argparse 错误转为稳定中文提示；仅允许白名单内的已知参数名，绝不回显原始未知参数、取值或子命令。"""
    if message.startswith("the following arguments are required: "):
        raw_missing = message.removeprefix("the following arguments are required: ")
        safe_missing = [part.strip() for part in raw_missing.split(",") if part.strip() in _ALLOWED_REQUIRED_LABELS]
        if safe_missing:
            return f"缺少必填参数：{', '.join(safe_missing)}"
        return "缺少必填参数"
    if message.startswith("unrecognized arguments:"):
        return "包含不支持的命令行参数，请仅使用允许的选项（禁止通过命令行传入密码）"
    if "expected one argument" in message:
        for opt in _ALLOWED_OPTION_NAMES:
            if f"argument {opt}:" in message:
                return f"参数 {opt} 缺少取值"
        return "存在缺少取值的命令行参数"
    if "one of the arguments" in message and "is required" in message:
        return "必须指定 --platform 或 --tenant 参数之一"
    if "not allowed with argument" in message:
        return "--platform 与 --tenant 参数不能同时指定"
    if "invalid choice:" in message:
        return (
            "无效的子命令或参数值，可用子命令："
            "create-platform-admin、reset-platform-admin-password、tenants、retention、platform"
        )
    return "命令行参数格式不正确，请使用 --help 查看允许的参数"


class _ChineseArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise _CliArgumentError(_translate_argparse_error(message))


def build_parser() -> argparse.ArgumentParser:
    parser = _ChineseArgumentParser(
        prog="python -m app.cli",
        description="数据分析后台服务器运维命令",
    )
    subparsers = parser.add_subparsers(dest="command", required=True, metavar="命令")

    create_parser = subparsers.add_parser(
        "create-platform-admin",
        help="创建平台管理员账号并打印一次随机初始密码",
        description="创建平台管理员账号；初始密码由系统随机生成，仅输出一次且首次登录必须修改。",
    )
    create_parser.add_argument("--username", required=True, help="用户名（3–32 位，仅限字母、数字、_、.、-）")
    create_parser.add_argument("--display-name", required=True, help="姓名")
    create_parser.add_argument("--email", required=True, help="邮箱地址")

    reset_parser = subparsers.add_parser(
        "reset-platform-admin-password",
        help="重置平台管理员密码、撤销全部活跃会话并写入平台审计",
        description="重置指定平台管理员密码；临时密码由系统随机生成，仅输出一次且下次登录必须修改。",
    )
    reset_parser.add_argument("--account", required=True, help="目标平台管理员账号（用户名或邮箱）")
    reset_parser.add_argument("--operator", required=True, help="执行人姓名或标识（必填）")
    reset_parser.add_argument("--reason", required=True, help="重置原因说明（必填）")

    register_tenants_subcommands(subparsers)

    retention_parser = subparsers.add_parser(
        "retention",
        help="审计分区与文件留存清理运维命令",
        description="同步执行平台审计或指定租户的审计分区与过期/孤立文件留存清理。",
    )
    retention_subparsers = retention_parser.add_subparsers(
        dest="retention_command",
        required=True,
        metavar="子命令",
    )
    retention_run_parser = retention_subparsers.add_parser(
        "run",
        help="同步执行留存清理并记录平台审计 retention.cli_run",
        description="同步执行平台审计留存清理（--platform）或指定租户留存清理（--tenant <编码>）。",
    )
    scope_group = retention_run_parser.add_mutually_exclusive_group(required=True)
    scope_group.add_argument("--platform", action="store_true", help="清理平台审计过期分区并预建未来分区")
    scope_group.add_argument("--tenant", metavar="编码", help="清理指定租户编码的审计分区、过期文件与孤立磁盘文件")

    platform_parser = subparsers.add_parser(
        "platform",
        help="平台高危双人审批第二层服务器命令组",
        description="仅在单平台管理员模式下对 platform_cli_single 高危审批单执行第二层复核。",
    )
    platform_subparsers = platform_parser.add_subparsers(
        dest="platform_command",
        required=True,
        metavar="子命令",
    )
    approve_parser = platform_subparsers.add_parser(
        "approve-high-risk",
        help="对单平台管理员高危审批单执行第二层复核并立即执行",
        description="仅允许复核 platform_cli_single 模式的待处理高危审批单，输出不含任何敏感值。",
    )
    approve_parser.add_argument("approval_id", help="高危审批单编号（UUID）")
    approve_parser.add_argument("--operator", required=True, help="第二复核人姓名或标识（1–64 字，必填）")
    approve_parser.add_argument("--reason", required=True, help="复核原因说明（1–200 字，必填）")

    return parser


def _resolve_os_user() -> str:
    """按进程真实 UID 从系统账户库解析当前操作系统用户，不信任 USER/LOGNAME 等环境变量。"""
    try:
        os_user = pwd.getpwuid(os.getuid()).pw_name.strip()
    except (KeyError, OSError) as exc:
        raise RuntimeError("无法根据当前进程 UID 获取操作系统用户名，已中止执行") from exc
    if not os_user:
        raise RuntimeError("无法根据当前进程 UID 获取操作系统用户名，已中止执行")
    return os_user


def _format_app_error(exc: AppError) -> str:
    fields = exc.detail.get("fields") if exc.detail else None
    if isinstance(fields, list) and len(fields) > 1:
        details: list[str] = []
        for item in fields:
            if isinstance(item, dict):
                msg = item.get("message")
                if isinstance(msg, str):
                    details.append(msg)
        if details:
            return f"错误：{'；'.join(details)}"
    return f"错误：{exc.message}"


async def _dispatch_command(
    args: argparse.Namespace,
    *,
    settings: Settings,
    alembic_config: Config | None,
    os_user: str,
    hostname: str,
    stdout: TextIO,
    stderr: TextIO,
) -> int:
    engine = create_platform_engine(settings.platform_database_url.get_secret_value())
    session_factory = create_platform_session_factory(engine)
    config_store = ConfigStore(
        platform_engine=engine,
        secret_box=SecretBox(settings.config_encryption_key.get_secret_value()),
        engine_pool=None,
    )
    try:
        await config_store.load_platform_snapshot()
        with bind_config_store(config_store):
            if args.command == "tenants":
                if args.tenants_command == "migrate":
                    return await run_tenants_migrate_cli(
                        engine,
                        tenant_code=args.tenant,
                        alembic_config=alembic_config,
                        os_user=os_user,
                        hostname=hostname,
                        stdout=stdout,
                        stderr=stderr,
                    )
                raise _CliArgumentError("无效的子命令或参数值，可用子命令：tenants migrate")

            if args.command == "retention":
                if args.retention_command != "run":
                    raise _CliArgumentError("无效的子命令或参数值，可用子命令：retention run")
                try:
                    plat_res, tenant_res = await run_retention_cli(
                        session_factory,
                        run_platform=bool(args.platform),
                        tenant_code=args.tenant,
                        storage_root=settings.file_storage_root,
                        os_user=os_user,
                        hostname=hostname,
                    )
                except ValueError as exc:
                    stderr.write(f"错误：{exc}\n")
                    return 1
                if plat_res is not None:
                    stdout.write(
                        "已完成平台审计留存清理：\n"
                        f"  已预建分区数：{plat_res.ensured_count}\n"
                        f"  已删除过期分区数：{len(plat_res.dropped_partitions)}\n"
                    )
                elif tenant_res is not None:
                    stdout.write(
                        f"已完成租户 {tenant_res.tenant_code} 留存清理：\n"
                        f"  已删除操作审计分区数：{len(tenant_res.ops_dropped)}\n"
                        f"  已删除数据访问审计分区数：{len(tenant_res.access_dropped)}\n"
                        f"  已清理到期导出文件数：{tenant_res.expired_exports_purged}\n"
                        f"  已清理超期暂存文件数：{tenant_res.staged_files_purged}\n"
                        f"  已清理到期已删文件数：{tenant_res.deleted_files_purged}\n"
                        f"  已清理孤立磁盘文件数：{tenant_res.orphan_files_deleted}\n"
                    )
                return 0

            async with session_factory() as session:
                if args.command == "create-platform-admin":
                    created = await create_platform_admin(
                        session,
                        username=args.username,
                        display_name=args.display_name,
                        email=args.email,
                        os_user=os_user,
                        hostname=hostname,
                    )
                    logger.info(
                        "服务器命令已创建平台管理员：account_id=%s username=%s os_user=%s",
                        created.account_id,
                        created.username,
                        os_user,
                    )
                    stdout.write(
                        "已创建平台管理员：\n"
                        f"  用户名：{created.username}\n"
                        f"  姓名：{created.display_name}\n"
                        f"  邮箱：{created.email}\n"
                        f"  初始密码（仅显示一次，首次登录必须修改）：{created.initial_password.get_secret_value()}\n"
                    )
                    return 0

                if args.command == "reset-platform-admin-password":
                    reset = await reset_platform_admin_password_cli(
                        session,
                        account_identifier=args.account,
                        operator=args.operator,
                        reason=args.reason,
                        os_user=os_user,
                        hostname=hostname,
                    )
                    logger.info(
                        "服务器命令已重置平台管理员密码：account_id=%s username=%s revoked=%d os_user=%s operator=%s",
                        reset.account_id,
                        reset.username,
                        reset.revoked_session_count,
                        os_user,
                        args.operator.strip(),
                    )
                    stdout.write(
                        "已重置平台管理员密码：\n"
                        f"  用户名：{reset.username}\n"
                        f"  邮箱：{reset.email}\n"
                        f"  已撤销活跃会话数：{reset.revoked_session_count}\n"
                        f"  临时密码（仅显示一次，下次登录必须修改）：{reset.temporary_password.get_secret_value()}\n"
                    )
                    return 0

                if args.command == "platform":
                    if args.platform_command != "approve-high-risk":
                        raise _CliArgumentError("无效的子命令或参数值，可用子命令：platform approve-high-risk")
                    try:
                        parsed_approval_id = UUID(str(args.approval_id).strip())
                    except ValueError as exc:
                        raise _CliArgumentError("审批单编号格式无效，必须为标准 UUID") from exc

                    cli_result = await approve_by_cli(
                        session,
                        approval_id=parsed_approval_id,
                        operator=args.operator,
                        reason=args.reason,
                        os_user=os_user,
                        hostname=hostname,
                    )
                    logger.info(
                        "服务器命令已复核平台高危审批单：approval_id=%s action=%s status=%s os_user=%s operator=%s",
                        cli_result.approval_id,
                        cli_result.action.value,
                        cli_result.status.value,
                        os_user,
                        args.operator.strip(),
                    )
                    stdout.write(
                        "高危审批单复核结果：\n"
                        f"  审批单编号：{cli_result.approval_id}\n"
                        f"  高危动作：{cli_result.action.value}\n"
                        f"  目标快照：{cli_result.target_summary}\n"
                        f"  执行状态：{cli_result.status.value}\n"
                    )
                    if cli_result.failure_reason:
                        stdout.write(f"  失败原因：{cli_result.failure_reason}\n")
                        return 1
                    return 0

                raise _CliArgumentError(
                    "无效的子命令，可用子命令："
                    "create-platform-admin、reset-platform-admin-password、tenants、retention、platform"
                )
    finally:
        await engine.dispose()


def main(
    argv: Sequence[str] | None = None,
    *,
    settings: Settings | None = None,
    env_file: Path | object | None = AUTO_ENV_FILE,
    alembic_config: Config | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """服务器运维命令入口，返回标准进程退出码（0 成功，非 0 失败）。"""
    out = sys.stdout if stdout is None else stdout
    err = sys.stderr if stderr is None else stderr
    configure_logging()

    parser = build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except _CliArgumentError as exc:
        err.write(f"参数错误：{exc}\n")
        return 2
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 1

    try:
        resolved_settings = settings if settings is not None else load_settings(env_file=env_file)
        os_user = _resolve_os_user()
        hostname = socket.gethostname()
        return asyncio.run(
            _dispatch_command(
                args,
                settings=resolved_settings,
                alembic_config=alembic_config,
                os_user=os_user,
                hostname=hostname,
                stdout=out,
                stderr=err,
            )
        )
    except SettingsError as exc:
        err.write(f"配置错误：{exc}\n")
        return 1
    except AppError as exc:
        err.write(f"{_format_app_error(exc)}\n")
        return 1
    except RuntimeError as exc:
        err.write(f"错误：{exc}\n")
        return 1
    except Exception as exc:
        logger.error(
            "服务器命令执行发生未预期异常",
            extra={"exception_type": type(exc).__qualname__},
        )
        err.write("执行失败：发生未预期的内部错误\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
