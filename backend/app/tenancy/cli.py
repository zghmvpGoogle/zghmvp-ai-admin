"""租户库迁移服务器命令子模块（挂载至 app.cli，仅输出安全中文汇总，绝不打印连接串或口令）。"""

import argparse
from typing import Final, TextIO

from alembic.config import Config
from sqlalchemy import select
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import AsyncEngine

from app.db.platform.audit import AuditActorType
from app.db.platform.session import create_platform_session_factory
from app.db.platform.tenants import Tenant, TenantLifecycleStatus
from app.tenancy.database import format_safe_database_error
from app.tenancy.migration_engine import resolve_migration_database_url
from app.tenancy.migrator import (
    MigrateAllTenantsResult,
    TenantMigrationOutcome,
    TenantMigrationResult,
    migrate_all_tenants,
    migrate_tenant,
)
from app.tenancy.naming import validate_tenant_code

_LIFECYCLE_LABELS: Final[dict[TenantLifecycleStatus, str]] = {
    TenantLifecycleStatus.PROVISIONING: "开通中",
    TenantLifecycleStatus.FAILED: "开通失败",
    TenantLifecycleStatus.READY: "已就绪",
    TenantLifecycleStatus.MAINTENANCE: "维护中",
    TenantLifecycleStatus.DISABLED: "已停用",
}


def _lifecycle_label(status: TenantLifecycleStatus) -> str:
    return _LIFECYCLE_LABELS[status]


def _format_single_result_line(result: TenantMigrationResult) -> str:
    status_label = _lifecycle_label(result.lifecycle_status)
    if result.outcome is TenantMigrationOutcome.SUCCEEDED:
        recovered_note = "（已从维护中恢复为已就绪）" if result.recovered_from_maintenance else ""
        return (
            f"  [成功] {result.tenant_code}：当前版本 {result.schema_revision}，状态 {status_label}{recovered_note}\n"
        )
    if result.outcome is TenantMigrationOutcome.IN_PROGRESS:
        reason = result.error_message or "迁移进行中"
        return f"  [进行中] {result.tenant_code}：{reason}（当前状态：{status_label}）\n"
    reason = result.error_message or "租户库迁移失败"
    return f"  [失败] {result.tenant_code}：{reason}（当前状态：{status_label}）\n"


def _write_single_summary(stdout: TextIO, result: TenantMigrationResult) -> None:
    succeeded_count = 1 if result.outcome is TenantMigrationOutcome.SUCCEEDED else 0
    failed_count = 1 if result.outcome is TenantMigrationOutcome.FAILED else 0
    in_progress_count = 1 if result.outcome is TenantMigrationOutcome.IN_PROGRESS else 0
    summary_line = f"  总计：1，成功：{succeeded_count}，失败：{failed_count}"
    if in_progress_count:
        summary_line += f"，进行中：{in_progress_count}"
    stdout.write("租户库迁移汇总（单租户续跑）：\n")
    stdout.write(f"{summary_line}\n")
    stdout.write(_format_single_result_line(result))


def _write_batch_summary(stdout: TextIO, summary: MigrateAllTenantsResult) -> None:
    counts_line = (
        f"  总计：{summary.total_considered}，执行：{len(summary.results)}，"
        f"成功：{len(summary.succeeded)}，失败：{len(summary.failed)}，跳过：{len(summary.skipped)}"
    )
    if summary.in_progress:
        counts_line += f"，进行中：{len(summary.in_progress)}"
    stdout.write("租户库批量迁移汇总：\n")
    stdout.write(f"{counts_line}\n")
    for item in summary.results:
        stdout.write(_format_single_result_line(item))
    for skipped in summary.skipped:
        stdout.write(f"  [跳过] {skipped.tenant_code}：{skipped.reason}\n")


def register_tenants_subcommands[P: argparse.ArgumentParser](
    subparsers: argparse._SubParsersAction[P],
) -> None:
    """向 app.cli 根解析器注册 tenants migrate 子命令。"""
    tenants_parser = subparsers.add_parser(
        "tenants",
        help="租户库运维命令（逐库迁移与单租户续跑）",
        description="执行全部租户库逐库迁移或单租户续跑迁移。",
    )
    tenants_subparsers = tenants_parser.add_subparsers(
        dest="tenants_command",
        required=True,
        metavar="子命令",
    )
    migrate_parser = tenants_subparsers.add_parser(
        "migrate",
        help="逐个迁移租户库到最新迁移版本，或通过 --tenant 续跑单个租户",
        description="按租户编码升序逐库迁移全部租户库（跳过开通中/开通失败）；指定 --tenant 时仅迁移该租户。",
    )
    migrate_parser.add_argument(
        "--tenant",
        required=False,
        default=None,
        help="仅迁移指定租户编码（单租户续跑）",
    )

    restore_parser = tenants_subparsers.add_parser(
        "restore",
        help="执行或续跑单租户 11 步灾备恢复与三方对账",
        description="按清单校验转储文件，新库恢复、改名交换并完成成员/队列/文件三方对账与单调计数前推。",
    )
    restore_parser.add_argument("--tenant", required=False, default=None, help="目标租户编码")
    restore_parser.add_argument(
        "--dump", required=False, default=None, help="带 .manifest.json 清单的 .dump 转储文件路径"
    )
    restore_parser.add_argument("--resume", required=False, default=None, help="从指定恢复运行编号（UUID）断点续跑")

    cleanup_parser = tenants_subparsers.add_parser(
        "restore-cleanup",
        help="核对库身份标记后删除单租户恢复保留的旧库",
        description="仅对已完成的恢复运行核对保留旧库身份标记一致后删除。",
    )
    cleanup_parser.add_argument("--run", required=True, help="已完成恢复运行编号（UUID）")


async def run_tenants_migrate_cli(
    platform_engine: AsyncEngine,
    *,
    migration_database_url: str | URL | None = None,
    tenant_code: str | None,
    alembic_config: Config | None,
    os_user: str,
    hostname: str,
    stdout: TextIO,
    stderr: TextIO,
) -> int:
    """执行 tenants migrate 服务器命令并返回标准退出码（全部成功返回 0，否则返回 1）。"""
    resolved_migration_url = resolve_migration_database_url(
        migration_database_url,
        platform_url=platform_engine.url,
    )
    if tenant_code is not None:
        clean_code = tenant_code.strip()
        if not clean_code:
            stderr.write("错误：租户编码不能为空\n")
            return 1
        try:
            validate_tenant_code(clean_code)
        except ValueError as exc:
            stderr.write(f"错误：{exc}\n")
            return 1

        session_factory = create_platform_session_factory(platform_engine)
        async with session_factory() as session:
            tenant = (await session.execute(select(Tenant).where(Tenant.code == clean_code))).scalar_one_or_none()
        if tenant is None:
            stderr.write(f"错误：未找到编码为 {clean_code} 的租户\n")
            return 1

        try:
            result = await migrate_tenant(
                tenant.id,
                platform_engine=platform_engine,
                migration_database_url=resolved_migration_url,
                alembic_config=alembic_config,
                actor_type=AuditActorType.CLI,
                os_user=os_user,
                hostname=hostname,
            )
        except Exception as exc:
            stderr.write(f"错误：{format_safe_database_error(exc, prefix='租户库迁移失败')}\n")
            return 1
        _write_single_summary(stdout, result)
        return 0 if result.outcome is TenantMigrationOutcome.SUCCEEDED else 1

    try:
        summary = await migrate_all_tenants(
            platform_engine=platform_engine,
            migration_database_url=resolved_migration_url,
            alembic_config=alembic_config,
            actor_type=AuditActorType.CLI,
            os_user=os_user,
            hostname=hostname,
        )
    except Exception as exc:
        stderr.write(f"错误：{format_safe_database_error(exc, prefix='租户库批量迁移失败')}\n")
        return 1
    _write_batch_summary(stdout, summary)
    return 0 if summary.all_succeeded else 1


__all__ = [
    "register_tenants_subcommands",
    "run_tenants_migrate_cli",
]
