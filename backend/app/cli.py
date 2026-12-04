"""服务器运维命令薄入口（与 app.main 同级）：仅解析参数并调用服务层，不直接操作数据表。"""

import argparse
import asyncio
import getpass
import logging
import socket
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import NoReturn, TextIO

from app.core.errors import AppError
from app.core.logging import configure_logging
from app.core.settings import AUTO_ENV_FILE, Settings, SettingsError, load_settings
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.modules.platform.service import create_platform_admin, reset_platform_admin_password_cli

logger = logging.getLogger(__name__)


class _CliArgumentError(Exception):
    """命令行参数解析错误（统一转为中文提示与退出码 2）。"""


def _translate_argparse_error(message: str) -> str:
    if message.startswith("the following arguments are required: "):
        missing = message.removeprefix("the following arguments are required: ")
        return f"缺少必填参数：{missing}"
    if message.startswith("unrecognized arguments: "):
        extra = message.removeprefix("unrecognized arguments: ")
        return f"不支持的命令行参数：{extra}"
    if "expected one argument" in message:
        return f"参数缺少取值：{message}"
    if "invalid choice:" in message:
        return f"无效的子命令或参数值：{message}"
    return f"参数错误：{message}"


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

    return parser


def _resolve_os_user() -> str:
    try:
        os_user = getpass.getuser().strip()
    except (OSError, KeyError, ImportError) as exc:
        raise RuntimeError("无法获取当前操作系统用户名，已中止执行") from exc
    if not os_user:
        raise RuntimeError("无法获取当前操作系统用户名，已中止执行")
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
    os_user: str,
    hostname: str,
    stdout: TextIO,
) -> int:
    engine = create_platform_engine(settings.platform_database_url.get_secret_value())
    session_factory = create_platform_session_factory(engine)
    try:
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

            raise _CliArgumentError(f"不支持的子命令：{args.command}")
    finally:
        await engine.dispose()


def main(
    argv: Sequence[str] | None = None,
    *,
    settings: Settings | None = None,
    env_file: Path | object | None = AUTO_ENV_FILE,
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
                os_user=os_user,
                hostname=hostname,
                stdout=out,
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
