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
from app.db.platform.audit import AuditActorType
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.modules.approvals.service import approve_by_cli
from app.modules.audit.service import run_retention_cli
from app.modules.ops.maintenance import (
    run_daily_backup,
    run_maintenance_preflight,
    run_maintenance_upgrade,
    run_rollback_platform,
)
from app.modules.ops.restore import (
    TenantRestoreError,
    run_tenant_restore,
    run_tenant_restore_cleanup,
)
from app.modules.ops.service import run_health_sweep
from app.modules.platform.service import create_platform_admin, reset_platform_admin_password_cli
from app.ops.egress_render import sync_egress_artifacts
from app.tasks.worker import check_worker_health
from app.tenancy import bind_migration_database_url, verify_platform_schema_head
from app.tenancy.backup import BackupToolError
from app.tenancy.cli import register_tenants_subcommands, run_tenants_migrate_cli

logger = logging.getLogger(__name__)

_DEFAULT_REPO_ROOT: Final[Path] = Path(__file__).resolve().parents[2]
_ALLOWED_OPTION_NAMES: Final[tuple[str, ...]] = (
    "--username",
    "--display-name",
    "--email",
    "--account",
    "--operator",
    "--reason",
    "--tenant",
    "--platform",
    "--check",
    "--repo-root",
    "--release",
    "--run",
    "--dump",
    "--resume",
    "--once",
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
            "create-platform-admin、reset-platform-admin-password、tenants、retention、platform、ops、maintenance"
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

    # 运维基线命令组（ops）
    ops_parser = subparsers.add_parser(
        "ops",
        help="运维基线命令（出网白名单渲染、Worker 探活、健康巡检与手动备份）",
        description="执行出网白名单同源渲染校验、Worker 心跳检查、运维健康巡检与每日备份手动触发。",
    )
    ops_subparsers = ops_parser.add_subparsers(dest="ops_command", required=True, metavar="子命令")

    egress_parser = ops_subparsers.add_parser(
        "render-egress",
        help="从核准供应商清单生成或校验出网白名单（deploy/egress/allowlist.conf 与 compose extra_hosts）",
    )
    egress_parser.add_argument("--check", action="store_true", help="仅校验生成物是否与核准清单一致，不一致返回非 0")
    egress_parser.add_argument("--repo-root", required=False, default=None, help="仓库根目录路径（默认自动推断）")

    ops_subparsers.add_parser(
        "worker-health",
        help="检查 60 秒内是否存在活跃 Procrastinate Worker 心跳（容器健康检查）",
    )

    sweep_parser = ops_subparsers.add_parser(
        "health-sweep",
        help="立即执行一次全量健康检查与告警状态机对账",
    )
    sweep_parser.add_argument(
        "--once",
        action="store_true",
        help="显式单次执行健康巡检（默认即为单次执行）",
    )

    backup_parser = ops_subparsers.add_parser(
        "backup",
        help="物理基础备份与逐库导出命令组",
    )
    backup_subparsers = backup_parser.add_subparsers(dest="backup_command", required=True, metavar="子命令")
    backup_subparsers.add_parser(
        "run",
        help="立即经迁移账号执行每日物理备份、逐库导出与留存清理",
    )

    # 维护窗口升级与平台回滚命令组（maintenance）
    maint_parser = subparsers.add_parser(
        "maintenance",
        help="维护窗口升级预检、执行与平台库回滚命令组",
        description="按 ADR 0006 维护窗口流程执行只读预检、冷备升级或平台库回滚。",
    )
    maint_subparsers = maint_parser.add_subparsers(dest="maintenance_command", required=True, metavar="子命令")

    preflight_parser = maint_subparsers.add_parser(
        "preflight",
        help="维护窗口只读预检（不中断线上服务）",
    )
    preflight_parser.add_argument("--release", required=True, help="目标发布镜像标签")

    upgrade_parser = maint_subparsers.add_parser(
        "upgrade",
        help="执行冷备 -> 平台单事务迁移 -> 逐库租户迁移 -> 校验（退出码 0/1/2/3/4）",
    )
    upgrade_parser.add_argument("--release", required=True, help="目标发布镜像标签")

    rollback_parser = maint_subparsers.add_parser(
        "rollback-platform",
        help="使用指定维护窗口运行的冷备改名恢复平台库",
    )
    rollback_parser.add_argument("--run", required=True, help="维护窗口运行编号（run_id）")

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


def _run_render_egress(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> int:
    repo_root = Path(args.repo_root).resolve() if args.repo_root else _DEFAULT_REPO_ROOT
    result = sync_egress_artifacts(repo_root, check_only=bool(args.check))
    if args.check:
        if result.in_sync:
            stdout.write(
                f"出网白名单校验通过（核准主机：{', '.join(result.hosts)}）："
                f"{result.allowlist_path.name} 与 {result.compose_path.name} 均已同步。\n"
            )
            return 0
        drifted: list[str] = []
        if not result.allowlist_in_sync:
            drifted.append(str(result.allowlist_path))
        if not result.compose_in_sync:
            drifted.append(str(result.compose_path))
        stderr.write(
            "出网白名单存在漂移，请执行 `uv run python -m app.cli ops render-egress` 重新生成：\n"
            f"  不一致文件：{', '.join(drifted)}\n"
        )
        return 1

    if result.updated_paths:
        updated_desc = "、".join(str(p) for p in result.updated_paths)
        stdout.write(f"已根据核准供应商清单（{', '.join(result.hosts)}）更新出网白名单：{updated_desc}\n")
    else:
        stdout.write(f"出网白名单已是最新（核准主机：{', '.join(result.hosts)}），无需修改。\n")
    return 0


async def _dispatch_pre_db_command(
    args: argparse.Namespace,
    *,
    settings: Settings,
    alembic_config: Config | None,
    os_user: str,
    hostname: str,
    stdout: TextIO,
    stderr: TextIO,
) -> int | None:
    """处理无需加载 ConfigStore 的运维命令（worker-health、maintenance、tenants restore / restore-cleanup）。"""
    alembic_ini = (
        Path(alembic_config.config_file_name) if (alembic_config and alembic_config.config_file_name) else None
    )

    if args.command == "ops" and args.ops_command == "worker-health":
        res = await check_worker_health(
            settings.platform_database_url.get_secret_value(),
            heartbeat_window_seconds=60,
        )
        if res.ok:
            stdout.write(f"Worker 健康检查通过（最近 60 秒活跃 Worker 数：{res.active_workers}）\n")
            return 0
        stderr.write(f"{res.message}\n")
        return 1

    if args.command == "maintenance":
        migration_url = settings.require_migration_database_url()
        backup_root = settings.require_backup_root()
        platform_url = settings.platform_database_url.get_secret_value()

        if args.maintenance_command == "preflight":
            pre = await run_maintenance_preflight(
                platform_database_url=platform_url,
                migration_database_url=migration_url,
                backup_root=backup_root,
                release_tag=args.release,
                alembic_ini=alembic_ini,
            )
            stdout.write(
                f"维护窗口升级预检（release={pre.release_tag}）：\n"
                f"  PG 主版本：{pre.pg_major_version}\n"
                f"  平台当前版本：{pre.platform_current_revision}，"
                f"待迁移修订数：{len(pre.platform_pending_revisions)}\n"
                f"  租户数：{len(pre.tenant_plans)}，运维互斥锁空闲：{'是' if pre.lock_free else '否'}\n"
                f"  备份卷可用空间：{pre.free_bytes // (1024**2)} MB（要求 ≥ {pre.required_bytes // (1024**2)} MB）\n"
            )
            if not pre.ok:
                for item in pre.errors:
                    stderr.write(f"预检失败：{item}\n")
                return 1
            stdout.write("维护窗口预检通过。\n")
            return 0

        if args.maintenance_command == "upgrade":
            upg = await run_maintenance_upgrade(
                platform_database_url=platform_url,
                migration_database_url=migration_url,
                backup_root=backup_root,
                release_tag=args.release,
                os_user=os_user,
                hostname=hostname,
                alembic_ini=alembic_ini,
                secret_box=SecretBox(settings.config_encryption_key.get_secret_value()),
            )
            stdout.write(
                f"维护窗口升级结果（run_id={upg.run_id}，release={upg.release_tag}）：\n"
                f"  退出码：{upg.exit_code}\n"
                f"  平台库版本：{upg.platform_revision}\n"
                f"  租户迁移成功数：{upg.migrated_tenant_count}，需核查数：{len(upg.failed_tenant_codes)}\n"
                f"  总耗时：{upg.duration_seconds:.2f} 秒\n"
            )
            if upg.failed_tenant_codes:
                stderr.write(
                    f"以下租户需核查迁移结果：{', '.join(upg.failed_tenant_codes)}。"
                    "请在 run.json 的 steps.migrate_tenants.tenant_issues 中核对执行及提交状态。\n"
                )
            if upg.unconfirmed_tenant_codes:
                stderr.write(
                    f"以下租户迁移终态未确认或被并发占锁：{', '.join(upg.unconfirmed_tenant_codes)}。"
                    "按 fail-closed 策略返回退出码 4，须保留全站维护开关并人工核查后再开放。\n"
                )
            if upg.exceeded_window_budget:
                stderr.write("警告：本次维护窗口升级总耗时已超过 30 分钟预算。\n")
            if upg.error_message:
                stderr.write(f"错误：{upg.error_message}\n")
            return upg.exit_code

        if args.maintenance_command == "rollback-platform":
            rb = await run_rollback_platform(
                platform_database_url=platform_url,
                migration_database_url=migration_url,
                backup_root=backup_root,
                run_id=args.run,
                os_user=os_user,
                hostname=hostname,
            )
            stdout.write(
                f"平台库回滚完成（run_id={rb.run_id}）：\n"
                f"  当前平台库：{rb.database_name}\n"
                f"  已保留旧库：{rb.preserved_database_name}\n"
                f"  恢复后迁移版本：{rb.restored_revision}\n"
                f"  总耗时：{rb.duration_seconds:.2f} 秒\n"
            )
            return 0

        raise _CliArgumentError("无效的 maintenance 子命令")

    return None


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
    pre_code = await _dispatch_pre_db_command(
        args,
        settings=settings,
        alembic_config=alembic_config,
        os_user=os_user,
        hostname=hostname,
        stdout=stdout,
        stderr=stderr,
    )
    if pre_code is not None:
        return pre_code

    engine = create_platform_engine(settings.platform_database_url.get_secret_value())
    session_factory = create_platform_session_factory(engine)
    config_store = ConfigStore(
        platform_engine=engine,
        secret_box=SecretBox(settings.config_encryption_key.get_secret_value()),
        engine_pool=None,
    )
    try:
        # 旧平台库可能连配置表都没有，先核对版本再加载快照，批量迁移和单租户续跑共用此入口。
        if args.command == "tenants" and args.tenants_command == "migrate":
            await verify_platform_schema_head(engine)
        await config_store.load_platform_snapshot()
        with bind_config_store(config_store):
            if args.command == "ops":
                if args.ops_command == "health-sweep":
                    report, sweep = await run_health_sweep(
                        session_factory,
                        platform_database_url=settings.platform_database_url.get_secret_value(),
                        file_storage_root=settings.file_storage_root,
                        backup_root=settings.backup_root,
                    )
                    stdout.write(
                        f"运维健康巡检完成（overall={report.overall.value}）：\n"
                        f"  活跃告警：{sweep.active_count}，新触发：{len(sweep.opened_keys)}，"
                        f"再提醒：{len(sweep.reminded_keys)}，已恢复：{len(sweep.resolved_keys)}\n"
                    )
                    return 0

                if args.ops_command == "backup" and args.backup_command == "run":
                    migration_url = settings.require_migration_database_url()
                    backup_root = settings.require_backup_root()
                    backup_res = await run_daily_backup(
                        platform_database_url=settings.platform_database_url.get_secret_value(),
                        migration_database_url=migration_url,
                        backup_root=backup_root,
                        actor_type=AuditActorType.CLI,
                        os_user=os_user,
                        hostname=hostname,
                    )
                    stdout.write(
                        f"每日备份已完成（日期={backup_res.backup_date}）：\n"
                        f"  物理基础备份校验：{'通过' if backup_res.base_backup_verified else '失败'}\n"
                        f"  逐库导出份数：{backup_res.dump_count}\n"
                        f"  清理过期备份数：{backup_res.pruned_backup_count}（留存 {backup_res.retention_days} 天）\n"
                        f"  WAL 清理：{'已执行' if backup_res.wal_cleaned else '跳过'}\n"
                        f"  总耗时：{backup_res.duration_seconds:.2f} 秒\n"
                    )
                    return 0

                raise _CliArgumentError("无效的 ops 子命令")

            if args.command == "tenants":
                if args.tenants_command == "migrate":
                    migration_url = settings.require_migration_database_url()
                    return await run_tenants_migrate_cli(
                        engine,
                        migration_database_url=migration_url,
                        tenant_code=args.tenant,
                        alembic_config=alembic_config,
                        os_user=os_user,
                        hostname=hostname,
                        stdout=stdout,
                        stderr=stderr,
                    )
                if args.tenants_command == "restore":
                    migration_url = settings.require_migration_database_url()
                    platform_url = settings.platform_database_url.get_secret_value()
                    alembic_ini = (
                        Path(alembic_config.config_file_name)
                        if alembic_config is not None and alembic_config.config_file_name
                        else None
                    )
                    resume_id: UUID | None = None
                    if args.resume:
                        try:
                            resume_id = UUID(str(args.resume).strip())
                        except ValueError as exc:
                            raise _CliArgumentError("参数 --resume 必须为标准 UUID") from exc
                    res = await run_tenant_restore(
                        platform_database_url=platform_url,
                        migration_database_url=migration_url,
                        file_storage_root=settings.file_storage_root,
                        tenant_code=args.tenant,
                        dump_path=Path(args.dump) if args.dump else None,
                        resume_run_id=resume_id,
                        os_user=os_user,
                        hostname=hostname,
                        alembic_ini=alembic_ini,
                    )
                    stdout.write(
                        f"单租户恢复已完成（run_id={res.run_id}，租户={res.tenant_code}）：\n"
                        f"  恢复点：{res.restore_point_at.isoformat()}\n"
                        f"  保留旧库：{res.preserved_database_name}\n"
                        f"  总耗时：{res.total_duration_seconds:.2f} 秒\n"
                    )
                    for step_name, timing in res.step_timings.items():
                        stdout.write(f"  - {step_name}: {timing.get('duration_seconds')}s\n")
                    return 0
                if args.tenants_command == "restore-cleanup":
                    migration_url = settings.require_migration_database_url()
                    platform_url = settings.platform_database_url.get_secret_value()
                    try:
                        cleanup_run_id = UUID(str(args.run).strip())
                    except ValueError as exc:
                        raise _CliArgumentError("参数 --run 必须为标准 UUID") from exc
                    cleanup = await run_tenant_restore_cleanup(
                        platform_database_url=platform_url,
                        migration_database_url=migration_url,
                        run_id=cleanup_run_id,
                        os_user=os_user,
                        hostname=hostname,
                    )
                    action_desc = "已删除" if cleanup.dropped else "已不存在（幂等跳过）"
                    stdout.write(
                        f"单租户恢复旧库清理完成（run_id={cleanup.run_id}，租户={cleanup.tenant_code}）："
                        f"{cleanup.preserved_database_name} {action_desc}\n"
                    )
                    return 0
                raise _CliArgumentError("无效的子命令或参数值，可用子命令：tenants migrate / restore / restore-cleanup")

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

                    mig_url = (
                        settings.migration_database_url.get_secret_value()
                        if settings.migration_database_url is not None
                        else None
                    )
                    with bind_migration_database_url(mig_url):
                        cli_result = await approve_by_cli(
                            session,
                            approval_id=parsed_approval_id,
                            operator=args.operator,
                            reason=args.reason,
                            os_user=os_user,
                            hostname=hostname,
                            storage_root=settings.file_storage_root,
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
                    "create-platform-admin、reset-platform-admin-password、tenants、retention、platform、ops、maintenance"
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
    if stdout is None:
        reconfigure_out = getattr(out, "reconfigure", None)
        if callable(reconfigure_out):
            reconfigure_out(encoding="utf-8", errors="replace")
    if stderr is None:
        reconfigure_err = getattr(err, "reconfigure", None)
        if callable(reconfigure_err):
            reconfigure_err(encoding="utf-8", errors="replace")
    configure_logging()

    parser = build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except _CliArgumentError as exc:
        err.write(f"参数错误：{exc}\n")
        return 2
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 1

    # 离线纯代码命令无需读取数据库/密钥配置，可在无 .env 的 CI 环境中直接执行
    if args.command == "ops" and args.ops_command == "render-egress":
        try:
            return _run_render_egress(args, stdout=out, stderr=err)
        except Exception as exc:
            err.write(f"错误：{exc}\n")
            return 1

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
    except _CliArgumentError as exc:
        err.write(f"参数错误：{exc}\n")
        return 2
    except SettingsError as exc:
        err.write(f"配置错误：{exc}\n")
        return 1
    except AppError as exc:
        err.write(f"{_format_app_error(exc)}\n")
        return 1
    except (BackupToolError, TenantRestoreError) as exc:
        err.write(f"错误：{exc}\n")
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
