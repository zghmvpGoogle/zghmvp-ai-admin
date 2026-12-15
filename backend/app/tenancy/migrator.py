"""租户库逐库迁移执行器：平台库迁移咨询锁、同进程 Alembic 互斥、行锁状态流转与单租户续跑（ADR 0006）。"""

import asyncio
import contextlib
import copy
import hashlib
import logging
import threading
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Final
from uuid import UUID

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import select, text
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from app.auth.catalog_sync import sync_permission_catalog
from app.auth.policy_version import PolicyChangePublisher, bump_policy_version
from app.core.cancellation import await_completion
from app.core.config_store import read_platform_attachment_retention_days
from app.db.platform import accounts as _platform_accounts  # noqa: F401  # 确保 Tenant 外键目标表已注册
from app.db.platform import plans as _platform_plans  # noqa: F401  # 确保 Tenant 外键目标表已注册
from app.db.platform.audit import (
    AuditAction,
    AuditActorType,
    AuditDetailScalar,
    AuditOutcome,
    record_platform_audit,
)
from app.db.platform.session import create_platform_session_factory
from app.db.platform.tenants import Tenant, TenantLifecycleStatus, TenantMigrationStatus
from app.tenancy.builtin_dictionaries import sync_builtin_dictionaries
from app.tenancy.database import (
    SafeTenancyError,
    TenantDatabaseIdentityMismatchError,
    TenantMigrationRevisionError,
    extract_pg_sqlstate,
    format_safe_database_error,
    is_platform_unavailable_error,
)
from app.tenancy.migration_engine import create_migration_sync_engine, resolve_migration_database_url
from app.tenancy.naming import build_tenant_database_url, parse_platform_database_url, tenant_identity_marker
from app.tenancy.routing import TenantEnginePool, dispose_tenant_engine, open_tenant_provisioning_session
from app.tenancy.schema_version import DEFAULT_ALEMBIC_INI, TENANT_ALEMBIC_SECTION

logger = logging.getLogger(__name__)

_MIGRATION_LOCK_NAMESPACE: Final[str] = "zghmvp:tenant_migration:"
_DEFAULT_SYSTEM_ACTOR_DESCRIPTION: Final[str] = "租户迁移执行器"
_MIGRATION_IN_PROGRESS_MESSAGE: Final[str] = "迁移进行中"
_CANCELLED_FAILURE_MESSAGE: Final[str] = "租户库迁移失败（CancelledError）：迁移任务被取消"

# Alembic 的 context / op 代理挂在模块全局变量上（非线程隔离），同进程内必须全程串行互斥；
# 跨进程不同租户仍通过平台库按租户维度的 PostgreSQL 咨询锁并行执行。
_ALEMBIC_GLOBAL_EXECUTION_LOCK: Final[threading.Lock] = threading.Lock()


class TenantNotFoundError(LookupError):
    """平台库中未找到目标租户记录。"""


class TenantMigrationLifecycleError(SafeTenancyError):
    """正式维护迁移遇到尚未完成开通（provisioning/failed）的租户时在锁内拒绝执行。"""


class _MigrationCancelledBeforeDdlError(Exception):
    """调用方协程在同步线程实际开始执行 Alembic DDL 前已被取消。"""


class TenantMigrationOutcome(StrEnum):
    """单租户迁移执行结果分类。"""

    SUCCEEDED = "succeeded"
    FAILED = "failed"
    IN_PROGRESS = "in_progress"


@dataclass(frozen=True)
class TenantMigrationResult:
    """单租户迁移执行结果。"""

    tenant_id: UUID
    tenant_code: str
    database_name: str
    outcome: TenantMigrationOutcome
    previous_revision: str | None
    schema_revision: str | None
    previous_lifecycle_status: TenantLifecycleStatus
    lifecycle_status: TenantLifecycleStatus
    migration_status: TenantMigrationStatus
    recovered_from_maintenance: bool = False
    status_persisted: bool | None = True
    error_message: str | None = None


class _MigrationCommitStage(StrEnum):
    """本次 migrate_tenant 调用对平台库实际已提交的写入阶段。"""

    NONE = "none"
    MIGRATING_COMMITTED = "migrating_committed"
    FINAL_COMMITTED = "final_committed"


@dataclass
class _MigrationStageTracker:
    """内部阶段跟踪：供批量迁移在异常逃逸时如实区分失败阶段（未更新 / 已置迁移中 / 终态已提交）。"""

    commit_stage: _MigrationCommitStage = _MigrationCommitStage.NONE
    final_result: TenantMigrationResult | None = None


@dataclass(frozen=True)
class SkippedTenantMigration:
    """批量迁移中被跳过的租户摘要（开通中 / 开通失败）。"""

    tenant_id: UUID
    tenant_code: str
    lifecycle_status: TenantLifecycleStatus
    reason: str


@dataclass(frozen=True)
class MigrateAllTenantsResult:
    """批量逐库迁移结构化汇总结果。"""

    results: tuple[TenantMigrationResult, ...]
    skipped: tuple[SkippedTenantMigration, ...]

    @property
    def total_considered(self) -> int:
        return len(self.results) + len(self.skipped)

    @property
    def succeeded(self) -> tuple[TenantMigrationResult, ...]:
        return tuple(item for item in self.results if item.outcome is TenantMigrationOutcome.SUCCEEDED)

    @property
    def failed(self) -> tuple[TenantMigrationResult, ...]:
        return tuple(item for item in self.results if item.outcome is TenantMigrationOutcome.FAILED)

    @property
    def in_progress(self) -> tuple[TenantMigrationResult, ...]:
        return tuple(item for item in self.results if item.outcome is TenantMigrationOutcome.IN_PROGRESS)

    @property
    def all_succeeded(self) -> bool:
        return all(item.outcome is TenantMigrationOutcome.SUCCEEDED for item in self.results)


def tenant_migration_lock_key(tenant_id: UUID) -> int:
    """将租户编号确定性映射为 64 位有符号整型 PostgreSQL 咨询锁键（与开通锁、建删库锁命名空间隔离）。"""
    if not isinstance(tenant_id, UUID):
        raise TypeError("租户编号必须为 UUID")
    digest = hashlib.blake2b(
        f"{_MIGRATION_LOCK_NAMESPACE}{tenant_id}".encode(),
        digest_size=8,
    ).digest()
    return int.from_bytes(digest, byteorder="big", signed=True)


def _validate_actor_params(
    *,
    actor_type: AuditActorType,
    os_user: str | None,
) -> None:
    if actor_type not in (AuditActorType.CLI, AuditActorType.SYSTEM):
        raise ValueError(f"租户迁移执行者仅支持 cli 或 system，收到：{actor_type!r}")
    if actor_type is AuditActorType.CLI and (os_user is None or not os_user.strip()):
        raise ValueError("以服务器命令（cli）执行租户迁移时必须提供非空 os_user")


def _build_audit_actor_fields(
    *,
    actor_type: AuditActorType,
    actor_description: str | None,
    os_user: str | None,
    hostname: str | None,
) -> tuple[str | None, dict[str, AuditDetailScalar]]:
    extra_detail: dict[str, AuditDetailScalar] = {}
    if actor_type is AuditActorType.CLI:
        assert os_user is not None
        extra_detail["os_user"] = os_user.strip()
        if hostname is not None and hostname.strip():
            extra_detail["hostname"] = hostname.strip()
        return None, extra_detail
    resolved_desc = (
        actor_description.strip()
        if actor_description is not None and actor_description.strip()
        else _DEFAULT_SYSTEM_ACTOR_DESCRIPTION
    )
    return resolved_desc, extra_detail


def _clone_and_validate_alembic_config(alembic_config: Config | None) -> tuple[Config, str]:
    """加载默认或克隆显式传入的租户 Alembic Config，并前置校验迁移树为唯一 head。"""
    from configparser import ConfigParser

    from app.tenancy.schema_version import load_alembic_config

    if alembic_config is None:
        if not DEFAULT_ALEMBIC_INI.is_file():
            raise RuntimeError(f"未找到 Alembic 配置文件：{DEFAULT_ALEMBIC_INI}")
        resolved = load_alembic_config(DEFAULT_ALEMBIC_INI, ini_section=TENANT_ALEMBIC_SECTION)
    else:
        if not isinstance(alembic_config, Config):
            raise TypeError("alembic_config 必须是 alembic.config.Config 实例")
        safe_attrs = {key: val for key, val in alembic_config.attributes.items() if key != "connection"}
        resolved = Config(
            file_=alembic_config.config_file_name,
            toml_file=alembic_config.toml_file_name,
            ini_section=alembic_config.config_ini_section,
            config_args=dict(alembic_config.config_args),
            attributes=safe_attrs,
        )
        if "file_config" not in alembic_config.__dict__ and alembic_config.config_file_name:
            ini_file = Path(alembic_config.config_file_name)
            resolved.config_args["here"] = ini_file.absolute().parent.as_posix()
            fc = ConfigParser(resolved.config_args)
            fc.read([ini_file], encoding="utf-8")
            resolved.file_config = fc
        else:
            resolved.file_config = copy.deepcopy(alembic_config.file_config)

    heads = ScriptDirectory.from_config(resolved).get_heads()
    if len(heads) != 1:
        raise RuntimeError(f"租户迁移树必须有且仅有一个 head，当前为：{', '.join(heads) or '无'}")
    return resolved, heads[0]


async def _lock_tenant_row(session: AsyncSession, tenant_id: UUID) -> Tenant:
    """在当前事务内以 SELECT ... FOR UPDATE 锁定租户行并刷新最新状态，缺失时抛 TenantNotFoundError。"""
    stmt = select(Tenant).where(Tenant.id == tenant_id).with_for_update().execution_options(populate_existing=True)
    tenant = (await session.execute(stmt)).scalar_one_or_none()
    if tenant is None:
        raise TenantNotFoundError(f"未找到租户（编号：{tenant_id}）")
    return tenant


async def _safe_dispose_tenant_engine(
    tenant_id: UUID,
    *,
    engine_pool: TenantEnginePool | None,
) -> None:
    """尽力释放该租户缓存连接池；仅记脱敏错误类型，不掩盖已有迁移结果。"""
    try:
        await dispose_tenant_engine(tenant_id, engine_pool=engine_pool)
    except Exception as exc:
        logger.warning(
            "释放租户缓存连接池失败",
            extra={"tenant_id": str(tenant_id), "error_type": type(exc).__name__},
        )


class _TenantDatabaseOperationError(RuntimeError):
    """租户库侧预检、DDL 或权限目录同步故障（隔离于平台库全局不可用故障）。"""

    def __init__(self, safe_message: str, *, failure_prefix: str) -> None:
        super().__init__(safe_message)
        self.safe_message = safe_message
        self.failure_prefix = failure_prefix


async def _precheck_tenant_database_connection(
    *,
    tenant_id: UUID,
    expected_database_name: str,
    session_factory: async_sessionmaker[AsyncSession],
    engine_pool: TenantEnginePool | None,
) -> None:
    """前置核对租户库身份与物理库名：平台库侧异常原样上抛，租户库侧连接/查询异常封装隔离。"""
    async with session_factory() as p_sess:
        prov_cm = open_tenant_provisioning_session(
            tenant_id,
            platform_session=p_sess,
            engine_pool=engine_pool,
        )
        # 平台库侧租户查询与 pg_shdescription 身份核对在此完成：真实平台库全局故障保持原样上抛
        prov_sess = await prov_cm.__aenter__()
        try:
            if p_sess.in_transaction():
                await p_sess.rollback()
        except BaseException as plat_exc:
            with contextlib.suppress(Exception):
                await prov_cm.__aexit__(type(plat_exc), plat_exc, plat_exc.__traceback__)
            raise

        precheck_exc: BaseException | None = None
        try:
            actual_db = (await prov_sess.execute(text("SELECT current_database()"))).scalar_one()
            if actual_db != expected_database_name:
                raise TenantDatabaseIdentityMismatchError("租户库连接核对失败：当前连接的数据库与登记库名不一致")
        except Exception as exc:
            precheck_exc = exc
            safe_msg = format_safe_database_error(exc, prefix="租户库迁移失败")
            raise _TenantDatabaseOperationError(safe_msg, failure_prefix="租户库迁移失败") from exc
        except BaseException as base_exc:
            precheck_exc = base_exc
            raise
        finally:
            try:
                if precheck_exc is not None:
                    await prov_cm.__aexit__(type(precheck_exc), precheck_exc, precheck_exc.__traceback__)
                else:
                    await prov_cm.__aexit__(None, None, None)
            except Exception as close_exc:
                if precheck_exc is None:
                    safe_close_msg = format_safe_database_error(close_exc, prefix="租户库迁移失败")
                    raise _TenantDatabaseOperationError(
                        safe_close_msg,
                        failure_prefix="租户库迁移失败",
                    ) from close_exc


async def _sync_permission_catalog_after_migration(
    *,
    tenant_id: UUID,
    platform_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    engine_pool: TenantEnginePool | None,
    schema_upgraded: bool = False,
) -> None:
    """非开通期逐库迁移 DDL 成功后同步权限目录与内置 tenant_admin 角色。"""
    async with (
        PolicyChangePublisher(platform_engine=platform_engine, cache=None) as publisher,
        session_factory() as p_sess,
    ):
        tenant_cm = open_tenant_provisioning_session(
            tenant_id,
            platform_session=p_sess,
            engine_pool=engine_pool,
        )
        # 平台库侧查询与身份核对在此阶段完成：真实平台库不可用故障保持原样上抛
        tenant_session = await tenant_cm.__aenter__()
        try:
            if p_sess.in_transaction():
                await p_sess.rollback()
        except BaseException as plat_exc:
            with contextlib.suppress(Exception):
                await tenant_cm.__aexit__(type(plat_exc), plat_exc, plat_exc.__traceback__)
            raise

        # 进入租户库读写与关闭阶段：任何租户库局部故障（含 57P01/OperationalError）均封装隔离，不误判为平台库宕机
        sync_exc_captured: BaseException | None = None
        try:
            sync_now = datetime.now(UTC)
            sync_result = await sync_permission_catalog(
                tenant_session,
                now=sync_now,
                publisher=publisher,
                tenant_id=tenant_id,
            )
            if schema_upgraded and not sync_result.changed:
                # 真实结构迁移完成后即使权限目录无增量变化，也确定性推进 policy_version 并广播 NOTIFY 淘汰旧缓存。
                await bump_policy_version(
                    tenant_session,
                    tenant_id=tenant_id,
                    publisher=publisher,
                )
            await sync_builtin_dictionaries(tenant_session, now=sync_now)
            await tenant_session.commit()
        except Exception as exc:
            sync_exc_captured = exc
            safe_msg = format_safe_database_error(exc, prefix="租户权限目录同步失败")
            raise _TenantDatabaseOperationError(safe_msg, failure_prefix="租户权限目录同步失败") from exc
        except BaseException as base_exc:
            sync_exc_captured = base_exc
            raise
        finally:
            try:
                if sync_exc_captured is not None:
                    await tenant_cm.__aexit__(
                        type(sync_exc_captured),
                        sync_exc_captured,
                        sync_exc_captured.__traceback__,
                    )
                else:
                    await tenant_cm.__aexit__(None, None, None)
            except Exception as close_exc:
                if sync_exc_captured is None:
                    safe_close_msg = format_safe_database_error(close_exc, prefix="租户权限目录同步失败")
                    raise _TenantDatabaseOperationError(
                        safe_close_msg,
                        failure_prefix="租户权限目录同步失败",
                    ) from close_exc


async def _release_lock_connection(
    lock_conn: AsyncConnection,
    *,
    lock_key: int | None,
    tenant_id: UUID,
) -> None:
    """显式释放平台库迁移咨询锁并关闭独立锁连接。"""
    try:
        if lock_key is not None:
            try:
                await lock_conn.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": lock_key})
            except Exception as exc:
                logger.warning(
                    "显式释放租户迁移咨询锁失败，将随连接关闭自动释放",
                    extra={"tenant_id": str(tenant_id), "error_type": type(exc).__name__},
                )
    finally:
        await lock_conn.close()


def _run_alembic_upgrade_sync(
    tenant_url: URL,
    tenant_id: UUID,
    expected_database_name: str,
    alembic_config: Config,
    expected_head: str,
    cancel_flag: threading.Event,
) -> str:
    """在同进程全局 Alembic 互斥锁保护下，于同一物理连接上核对库身份标记后执行真实 alembic upgrade head。"""
    expected_marker = tenant_identity_marker(tenant_id)

    with _ALEMBIC_GLOBAL_EXECUTION_LOCK:
        if cancel_flag.is_set():
            raise _MigrationCancelledBeforeDdlError

        sync_engine = create_migration_sync_engine(tenant_url)
        try:
            with sync_engine.connect() as sync_conn:
                # 在实际执行 DDL 的同一物理连接上核对当前库名与库身份标记，防止预检后同名换库
                identity_row = sync_conn.execute(
                    text(
                        "SELECT current_database(), pg_catalog.shobj_description(oid, 'pg_database') "
                        "FROM pg_catalog.pg_database "
                        "WHERE datname = current_database()"
                    )
                ).one_or_none()
                sync_conn.commit()

                actual_db = str(identity_row[0]) if identity_row is not None and identity_row[0] is not None else ""
                actual_marker = (
                    str(identity_row[1]) if identity_row is not None and identity_row[1] is not None else None
                )
                if actual_db != expected_database_name:
                    raise TenantDatabaseIdentityMismatchError("租户库连接核对失败：当前连接的数据库与登记库名不一致")
                if actual_marker != expected_marker:
                    logger.error(
                        "实际迁移连接核对库身份标记失败，已拒绝执行 DDL",
                        extra={
                            "tenant_id": str(tenant_id),
                            "database_name": expected_database_name,
                            "marker_present": actual_marker is not None,
                        },
                    )
                    raise TenantDatabaseIdentityMismatchError("租户库身份核对失败，已拒绝执行迁移")

                if cancel_flag.is_set():
                    raise _MigrationCancelledBeforeDdlError

                alembic_config.attributes["connection"] = sync_conn
                try:
                    command.upgrade(alembic_config, "head")
                    revisions = [
                        str(row[0]) for row in sync_conn.execute(text("SELECT version_num FROM alembic_version")).all()
                    ]
                    sync_conn.commit()
                finally:
                    alembic_config.attributes.pop("connection", None)

            if len(revisions) != 1 or revisions[0] != expected_head:
                raise TenantMigrationRevisionError("迁移后版本号与目标迁移树 head 不一致")
            return revisions[0]
        finally:
            sync_engine.dispose()


async def _wait_for_migration_ddl(
    future: asyncio.Future[str], cancel_flag: threading.Event, cancellations: list[asyncio.CancelledError]
) -> str:
    """等待实际 DDL 结果。尚未执行的线程可放弃，已经执行的线程必须在解锁前完成。"""
    while not future.done():
        try:
            await asyncio.wait((future,))
        except asyncio.CancelledError as exc:
            cancel_flag.set()
            if not cancellations:
                cancellations.append(exc)
    try:
        return future.result()
    except _MigrationCancelledBeforeDdlError:
        # 只有收到外部取消后才会设置线程标志，仍须回写迁移失败和审计。
        raise cancellations[0] from None
    except Exception as exc:
        raise _TenantDatabaseOperationError(
            format_safe_database_error(exc, prefix="租户库迁移失败"), failure_prefix="租户库迁移失败"
        ) from exc


async def migrate_tenant(
    tenant_id: UUID,
    *,
    platform_engine: AsyncEngine,
    migration_database_url: str | URL | None = None,
    alembic_config: Config | None = None,
    engine_pool: TenantEnginePool | None = None,
    actor_type: AuditActorType = AuditActorType.SYSTEM,
    actor_description: str | None = None,
    os_user: str | None = None,
    hostname: str | None = None,
    allow_provisioning: bool = False,
) -> TenantMigrationResult:
    """对单个租户执行逐库迁移：取平台库咨询锁、核对库身份、经迁移账号升级到 head、记录版本/状态与审计。

    并发与锁约定：
    - 跨进程并发：在平台库独立连接上采用非阻塞 pg_try_advisory_lock（按 tenant_id 隔离），同一租户
      已有迁移在进行中时立即返回 IN_PROGRESS（"迁移进行中"），绝不覆写状态；不同租户跨进程可并行。
    - 同进程并发：由于 Alembic 将 context / op 代理安装在模块全局变量上，进程内对 Alembic 环境的
      建立、执行与卸载通过模块级互斥锁串行化，避免跨租户污染连接代理。
    - 取消安全：从首次提交 migrating 到最终状态/审计持久化并释放平台库咨询锁全过程受取消保护；
      外部取消不会提前解锁，也不会被静默吞掉，安全收尾并释放锁后必向上传播 CancelledError。
    """
    return await _migrate_tenant_impl(
        tenant_id,
        platform_engine=platform_engine,
        migration_database_url=migration_database_url,
        alembic_config=alembic_config,
        engine_pool=engine_pool,
        actor_type=actor_type,
        actor_description=actor_description,
        os_user=os_user,
        hostname=hostname,
        allow_provisioning=allow_provisioning,
        stage_tracker=_MigrationStageTracker(),
    )


def _lock_release_failure(
    final_result: TenantMigrationResult, commit_stage: _MigrationCommitStage, release_error: Exception
) -> TenantMigrationResult:
    """按已经提交的阶段汇报清理故障，保留实际版本与租户生命周期。"""
    if commit_stage is _MigrationCommitStage.FINAL_COMMITTED:
        release_prefix = "租户库迁移状态已提交但释放锁连接失败"
        persisted_flag: bool | None = True
    elif commit_stage is _MigrationCommitStage.MIGRATING_COMMITTED:
        release_prefix = "租户库迁移已置为迁移中但释放锁连接失败"
        persisted_flag = None
    else:
        release_prefix = "租户库迁移未提交状态且释放锁连接失败"
        persisted_flag = False
    safe_release_err = format_safe_database_error(release_error, prefix=release_prefix)
    logger.error(
        release_prefix,
        extra={
            "tenant_id": str(final_result.tenant_id),
            "tenant_code": final_result.tenant_code,
            "database_name": final_result.database_name,
            "commit_stage": commit_stage.value,
            "error_type": type(release_error).__name__,
            "sqlstate": extract_pg_sqlstate(release_error),
        },
    )
    return replace(
        final_result,
        outcome=TenantMigrationOutcome.FAILED,
        status_persisted=persisted_flag,
        error_message=safe_release_err,
    )


@dataclass(frozen=True, slots=True)
class _MigrationRun:
    """单次迁移使用的会话、操作人和进度。每个租户独享提交记录和取消信号。"""

    tenant_id: UUID
    platform_engine: AsyncEngine
    session_factory: async_sessionmaker[AsyncSession]
    engine_pool: TenantEnginePool | None
    allow_provisioning: bool
    actor_type: AuditActorType
    actor_description: str | None
    actor_detail: dict[str, AuditDetailScalar]
    stage: _MigrationStageTracker
    cancellations: list[asyncio.CancelledError]


async def _persist_migration_result(
    run: _MigrationRun, *, previous_revision: str | None, migrated_revision: str | None, failure: str | None
) -> TenantMigrationResult:
    """按行锁内的最新状态回写版本及审计。目录同步失败时即使 DDL 成功也保留原版本。"""
    async with run.session_factory() as session:
        tenant = await _lock_tenant_row(session, run.tenant_id)
        before = tenant.lifecycle_status
        tenant.migration_status_changed_at = datetime.now(UTC)
        tenant.migration_error = failure
        recovered = failure is None and before is TenantLifecycleStatus.MAINTENANCE
        action: AuditAction | None = None
        detail: dict[str, AuditDetailScalar] = {}
        if failure is not None:
            tenant.migration_status = TenantMigrationStatus.FAILED
            if before is TenantLifecycleStatus.READY:
                tenant.lifecycle_status = TenantLifecycleStatus.MAINTENANCE
            # 停用状态保留，开通中与开通失败的审计由开通任务负责。
            if before in (
                TenantLifecycleStatus.READY,
                TenantLifecycleStatus.MAINTENANCE,
                TenantLifecycleStatus.DISABLED,
            ):
                action = AuditAction.TENANT_MIGRATION_FAILED
                detail = {"current_revision": tenant.schema_revision, "error_summary": failure}
        else:
            assert migrated_revision is not None
            tenant.schema_revision = migrated_revision
            tenant.migration_status = TenantMigrationStatus.COMPLETED
            if recovered:
                tenant.lifecycle_status = TenantLifecycleStatus.READY
                action = AuditAction.TENANT_MIGRATION_RECOVERED
                detail = {"previous_revision": previous_revision, "schema_revision": migrated_revision}

        if action is not None:
            await record_platform_audit(
                session,
                actor_type=run.actor_type,
                actor_description=run.actor_description,
                action=action,
                target_type="tenant",
                target_id=tenant.id,
                outcome=AuditOutcome.ALLOWED,
                detail={
                    "tenant_code": tenant.code,
                    "database_name": tenant.database_name,
                    "from_lifecycle_status": before.value,
                    "to_lifecycle_status": tenant.lifecycle_status.value,
                    **detail,
                    **run.actor_detail,
                },
            )
        result = TenantMigrationResult(
            tenant_id=tenant.id,
            tenant_code=tenant.code,
            database_name=tenant.database_name,
            outcome=TenantMigrationOutcome.SUCCEEDED if failure is None else TenantMigrationOutcome.FAILED,
            previous_revision=previous_revision,
            schema_revision=tenant.schema_revision,
            previous_lifecycle_status=before,
            lifecycle_status=tenant.lifecycle_status,
            migration_status=tenant.migration_status,
            recovered_from_maintenance=recovered,
            status_persisted=True,
            error_message=failure,
        )
        await session.commit()
        # 退出会话也可能抛错，批量汇总此时必须能看到已经提交的真实结果。
        run.stage.commit_stage = _MigrationCommitStage.FINAL_COMMITTED
        run.stage.final_result = result
        return result


async def _upgrade_tenant_database(
    run: _MigrationRun, *, database_name: str, migration_url: URL, config: Config, expected_head: str
) -> str:
    """预检并排空旧连接池，再在实际 DDL 连接上二次核对库身份。"""
    await _precheck_tenant_database_connection(
        tenant_id=run.tenant_id,
        expected_database_name=database_name,
        session_factory=run.session_factory,
        engine_pool=run.engine_pool,
    )
    try:
        await dispose_tenant_engine(run.tenant_id, engine_pool=run.engine_pool)
    except Exception as exc:
        raise _TenantDatabaseOperationError(
            format_safe_database_error(exc, prefix="租户库迁移失败"),
            failure_prefix="租户库迁移失败",
        ) from exc
    cancel_flag = threading.Event()
    future = asyncio.get_running_loop().run_in_executor(
        None,
        _run_alembic_upgrade_sync,
        build_tenant_database_url(migration_url, database_name),
        run.tenant_id,
        database_name,
        config,
        expected_head,
        cancel_flag,
    )
    return await _wait_for_migration_ddl(future, cancel_flag, run.cancellations)


async def _finish_migration(
    run: _MigrationRun, *, previous_revision: str | None, migrated_revision: str | None, failure: str | None
) -> TenantMigrationResult:
    """失败时先尽力清理。成功后清理异常要向上报告，同时保留已提交的版本和审计。"""
    if failure is not None:
        await _safe_dispose_tenant_engine(run.tenant_id, engine_pool=run.engine_pool)
    result = await _persist_migration_result(
        run,
        previous_revision=previous_revision,
        migrated_revision=migrated_revision,
        failure=failure,
    )
    if failure is not None:
        return result
    log_fields = {
        "tenant_id": str(result.tenant_id),
        "tenant_code": result.tenant_code,
        "database_name": result.database_name,
    }
    try:
        await dispose_tenant_engine(run.tenant_id, engine_pool=run.engine_pool)
    except Exception as exc:
        prefix = "租户库迁移已完成但清理缓存连接池失败"
        logger.error(
            prefix, extra={**log_fields, "error_type": type(exc).__name__, "sqlstate": extract_pg_sqlstate(exc)}
        )
        return replace(
            result, outcome=TenantMigrationOutcome.FAILED, error_message=format_safe_database_error(exc, prefix=prefix)
        )
    logger.info(
        "租户库迁移成功",
        extra={
            **log_fields,
            "schema_revision": result.schema_revision,
            "recovered_from_maintenance": result.recovered_from_maintenance,
        },
    )
    return result


async def _migrate_locked_tenant(
    run: _MigrationRun, *, migration_url: URL, config: Config, expected_head: str
) -> TenantMigrationResult:
    """只在持有迁移锁时执行。平台首笔提交是开始承担终态回写责任的分界。"""
    previous_revision: str | None = None
    migrated_revision: str | None = None
    failure: str | None = None
    failure_prefix = "租户库迁移失败"
    log_fields = {"tenant_id": str(run.tenant_id)}
    try:
        async with run.session_factory() as session:
            tenant = await _lock_tenant_row(session, run.tenant_id)
            if not run.allow_provisioning and tenant.lifecycle_status in {
                TenantLifecycleStatus.PROVISIONING,
                TenantLifecycleStatus.FAILED,
            }:
                label = "开通中" if tenant.lifecycle_status is TenantLifecycleStatus.PROVISIONING else "开通失败"
                raise TenantMigrationLifecycleError(f"租户处于「{label}」状态，尚未完成开通，禁止通过维护迁移执行")
            database_name = tenant.database_name
            log_fields.update(tenant_code=tenant.code, database_name=database_name)
            previous_revision = tenant.schema_revision
            config.attributes["deleted_attachment_days"] = await read_platform_attachment_retention_days(session)
            tenant.migration_status = TenantMigrationStatus.MIGRATING
            tenant.migration_status_changed_at = datetime.now(UTC)
            await await_completion(session.commit(), cancel_sink=run.cancellations)
            run.stage.commit_stage = _MigrationCommitStage.MIGRATING_COMMITTED

        if run.cancellations:
            raise run.cancellations[0]
        migrated_revision = await _upgrade_tenant_database(
            run,
            database_name=database_name,
            migration_url=migration_url,
            config=config,
            expected_head=expected_head,
        )
        if not run.allow_provisioning:
            failure_prefix = "租户权限目录同步失败"
            await await_completion(
                _sync_permission_catalog_after_migration(
                    tenant_id=run.tenant_id,
                    platform_engine=run.platform_engine,
                    session_factory=run.session_factory,
                    engine_pool=run.engine_pool,
                    schema_upgraded=(migrated_revision != previous_revision),
                ),
                cancel_sink=run.cancellations,
            )
    except asyncio.CancelledError as exc:
        if run.stage.commit_stage is _MigrationCommitStage.NONE:
            raise
        if not run.cancellations:
            run.cancellations.append(exc)
        # 外部取消已延后。被取消的子任务只记录一次失败，不能重放已开始的目录同步。
        failure = _CANCELLED_FAILURE_MESSAGE
    except Exception as exc:
        if run.stage.commit_stage is _MigrationCommitStage.NONE:
            raise
        if isinstance(exc, _TenantDatabaseOperationError):
            cause = exc.__cause__ if exc.__cause__ is not None else exc
            failure_prefix = exc.failure_prefix
            failure = exc.safe_message
        else:
            if is_platform_unavailable_error(exc):
                raise
            cause = exc
            failure = format_safe_database_error(exc, prefix=failure_prefix)
        logger.error(
            failure_prefix,
            extra={**log_fields, "error_type": type(cause).__name__, "sqlstate": extract_pg_sqlstate(cause)},
        )

    return await await_completion(
        _finish_migration(
            run, previous_revision=previous_revision, migrated_revision=migrated_revision, failure=failure
        ),
        cancel_sink=run.cancellations,
    )


async def _migrate_tenant_impl(
    tenant_id: UUID,
    *,
    platform_engine: AsyncEngine,
    migration_database_url: str | URL | None,
    alembic_config: Config | None,
    engine_pool: TenantEnginePool | None,
    actor_type: AuditActorType,
    actor_description: str | None,
    os_user: str | None,
    hostname: str | None,
    allow_provisioning: bool,
    stage_tracker: _MigrationStageTracker,
) -> TenantMigrationResult:
    if not isinstance(tenant_id, UUID):
        raise TypeError("租户编号必须为 UUID")
    _validate_actor_params(actor_type=actor_type, os_user=os_user)

    isolated_cfg, expected_head = _clone_and_validate_alembic_config(alembic_config)
    platform_url = parse_platform_database_url(platform_engine.url)
    migration_url = resolve_migration_database_url(migration_database_url, platform_url=platform_url)
    lock_key = tenant_migration_lock_key(tenant_id)

    resolved_desc, actor_detail = _build_audit_actor_fields(
        actor_type=actor_type,
        actor_description=actor_description,
        os_user=os_user,
        hostname=hostname,
    )
    run = _MigrationRun(
        tenant_id=tenant_id,
        platform_engine=platform_engine,
        session_factory=create_platform_session_factory(platform_engine),
        engine_pool=engine_pool,
        allow_provisioning=allow_provisioning,
        actor_type=actor_type,
        actor_description=resolved_desc,
        actor_detail=actor_detail,
        stage=stage_tracker,
        cancellations=[],
    )
    # 独立 NullPool 连接持有会话级咨询锁，确保无论正常结束、异常还是取消收尾，最终必释放锁
    lock_engine = create_async_engine(
        platform_url,
        isolation_level="AUTOCOMMIT",
        poolclass=NullPool,
        hide_parameters=True,
    )
    lock_conn: AsyncConnection | None = None
    lock_acquired = False
    final_result: TenantMigrationResult | None = None
    release_errors: list[tuple[str, Exception]] = []
    unwinding_exc: BaseException | None = None
    try:
        lock_conn = await lock_engine.connect()
        lock_acquired = bool(
            (await lock_conn.execute(text("SELECT pg_try_advisory_lock(:key)"), {"key": lock_key})).scalar_one()
        )
        if not lock_acquired:
            async with run.session_factory() as p_sess:
                current = await p_sess.get(Tenant, tenant_id, populate_existing=True)
                if current is None:
                    raise TenantNotFoundError(f"未找到租户（编号：{tenant_id}）")
                logger.warning(
                    "租户迁移咨询锁已被占用，跳过重复执行",
                    extra={"tenant_id": str(tenant_id), "tenant_code": current.code},
                )
                final_result = TenantMigrationResult(
                    tenant_id=current.id,
                    tenant_code=current.code,
                    database_name=current.database_name,
                    outcome=TenantMigrationOutcome.IN_PROGRESS,
                    previous_revision=current.schema_revision,
                    schema_revision=current.schema_revision,
                    previous_lifecycle_status=current.lifecycle_status,
                    lifecycle_status=current.lifecycle_status,
                    migration_status=current.migration_status,
                    status_persisted=False,
                    error_message=_MIGRATION_IN_PROGRESS_MESSAGE,
                )
        else:
            final_result = await _migrate_locked_tenant(
                run,
                migration_url=migration_url,
                config=isolated_cfg,
                expected_head=expected_head,
            )
    except BaseException as exc:
        unwinding_exc = exc
        # 平台故障、终态提交及其会话退出异常均须原样传播，解锁前收回本轮已建立的租户连接池。
        if stage_tracker.commit_stage is not _MigrationCommitStage.NONE:
            await await_completion(
                _safe_dispose_tenant_engine(tenant_id, engine_pool=engine_pool), cancel_sink=run.cancellations
            )
        raise
    finally:
        if lock_conn is not None:
            try:
                await await_completion(
                    _release_lock_connection(
                        lock_conn,
                        lock_key=lock_key if lock_acquired else None,
                        tenant_id=tenant_id,
                    ),
                    cancel_sink=run.cancellations,
                )
            except Exception as exc:
                release_errors.append(("lock_connection", exc))
        try:
            await await_completion(lock_engine.dispose(), cancel_sink=run.cancellations)
        except Exception as exc:
            release_errors.append(("lock_engine", exc))

        # 主异常和延迟取消会跳过下方的结果转换，第二个清理错误也不会进入返回值。
        for index, (step, error) in enumerate(release_errors):
            if index == 0 and unwinding_exc is None and not run.cancellations:
                continue
            logger.error(
                "租户迁移收尾时释放锁资源失败",
                extra={
                    "tenant_id": str(tenant_id),
                    "commit_stage": stage_tracker.commit_stage.value,
                    "cleanup_step": step,
                    "error_type": type(error).__name__,
                    "sqlstate": extract_pg_sqlstate(error),
                },
            )

        # 外部取消具有最高优先级：若写回或释放阶段已收到调用者取消，即便随后叠加 lock_timeout 等普通异常，
        # 也须先记录脱敏诊断并在尝试释放资源后优先重新抛出 CancelledError，防止批量入口继续启动下一租户
        if run.cancellations and not isinstance(unwinding_exc, asyncio.CancelledError):
            if unwinding_exc is not None:
                logger.error(
                    "租户迁移在取消收尾期间发生异常，优先传播取消信号",
                    extra={
                        "tenant_id": str(tenant_id),
                        "error_type": type(unwinding_exc).__name__,
                        "sqlstate": extract_pg_sqlstate(unwinding_exc),
                    },
                )
            raise run.cancellations[0]

    if release_errors:
        _, release_error = release_errors[0]
        if is_platform_unavailable_error(release_error):
            raise release_error
        assert final_result is not None
        return _lock_release_failure(final_result, stage_tracker.commit_stage, release_error)

    assert final_result is not None
    return final_result


async def migrate_all_tenants(
    *,
    platform_engine: AsyncEngine,
    migration_database_url: str | URL | None = None,
    alembic_config: Config | None = None,
    engine_pool: TenantEnginePool | None = None,
    actor_type: AuditActorType = AuditActorType.SYSTEM,
    actor_description: str | None = None,
    os_user: str | None = None,
    hostname: str | None = None,
) -> MigrateAllTenantsResult:
    """按租户编码升序逐个迁移全部租户库：跳过开通中/开通失败，单租户局部故障不中断其余租户。"""
    _validate_actor_params(actor_type=actor_type, os_user=os_user)
    # 提前校验 Alembic 配置单 head 与迁移账号连接串，避免进入逐库循环后才发现配置损坏
    _clone_and_validate_alembic_config(alembic_config)
    resolved_migration_url = resolve_migration_database_url(
        migration_database_url,
        platform_url=platform_engine.url,
    )

    session_factory = create_platform_session_factory(platform_engine)
    async with session_factory() as p_sess:
        stmt = select(
            Tenant.id,
            Tenant.code,
            Tenant.database_name,
            Tenant.lifecycle_status,
            Tenant.schema_revision,
            Tenant.migration_status,
        ).order_by(Tenant.code)
        rows = (await p_sess.execute(stmt)).all()

    results: list[TenantMigrationResult] = []
    skipped: list[SkippedTenantMigration] = []

    for row_tenant_id, row_code, row_db_name, row_lifecycle, row_revision, row_migration_status in rows:
        if row_lifecycle is TenantLifecycleStatus.PROVISIONING:
            skipped.append(
                SkippedTenantMigration(
                    tenant_id=row_tenant_id,
                    tenant_code=row_code,
                    lifecycle_status=row_lifecycle,
                    reason="租户正在开通中，已跳过",
                )
            )
            continue
        if row_lifecycle is TenantLifecycleStatus.FAILED:
            skipped.append(
                SkippedTenantMigration(
                    tenant_id=row_tenant_id,
                    tenant_code=row_code,
                    lifecycle_status=row_lifecycle,
                    reason="租户开通失败，已跳过",
                )
            )
            continue

        stage_tracker = _MigrationStageTracker()
        try:
            result = await _migrate_tenant_impl(
                row_tenant_id,
                platform_engine=platform_engine,
                migration_database_url=resolved_migration_url,
                alembic_config=alembic_config,
                engine_pool=engine_pool,
                actor_type=actor_type,
                actor_description=actor_description,
                os_user=os_user,
                hostname=hostname,
                allow_provisioning=False,
                stage_tracker=stage_tracker,
            )
            results.append(result)
        except TenantMigrationLifecycleError as exc:
            skipped.append(
                SkippedTenantMigration(
                    tenant_id=row_tenant_id,
                    tenant_code=row_code,
                    lifecycle_status=row_lifecycle,
                    reason=exc.safe_message,
                )
            )
        except TenantNotFoundError:
            skipped.append(
                SkippedTenantMigration(
                    tenant_id=row_tenant_id,
                    tenant_code=row_code,
                    lifecycle_status=row_lifecycle,
                    reason="租户记录已不存在，已跳过",
                )
            )
        except Exception as exc:
            # 平台库整体不可用属全局故障，必须立即中断；单租户局部故障（如行锁超时）按实际阶段如实隔离汇总
            if is_platform_unavailable_error(exc):
                raise
            safe_error = format_safe_database_error(exc, prefix="租户库迁移失败")
            logger.error(
                "批量迁移中单租户发生局部执行失败，已隔离并继续处理后续租户",
                extra={
                    "tenant_id": str(row_tenant_id),
                    "tenant_code": row_code,
                    "database_name": row_db_name,
                    "error_type": type(exc).__name__,
                    "sqlstate": extract_pg_sqlstate(exc),
                    "commit_stage": stage_tracker.commit_stage.value,
                },
            )
            if (
                stage_tracker.commit_stage is _MigrationCommitStage.FINAL_COMMITTED
                and stage_tracker.final_result is not None
            ):
                persisted = stage_tracker.final_result
                results.append(
                    replace(
                        persisted,
                        outcome=TenantMigrationOutcome.FAILED,
                        status_persisted=True,
                        error_message=f"{safe_error}（最终状态已提交，收尾阶段发生异常）",
                    )
                )
            elif stage_tracker.commit_stage is _MigrationCommitStage.MIGRATING_COMMITTED:
                results.append(
                    TenantMigrationResult(
                        tenant_id=row_tenant_id,
                        tenant_code=row_code,
                        database_name=row_db_name,
                        outcome=TenantMigrationOutcome.FAILED,
                        previous_revision=row_revision,
                        schema_revision=row_revision,
                        previous_lifecycle_status=row_lifecycle,
                        lifecycle_status=row_lifecycle,
                        migration_status=TenantMigrationStatus.MIGRATING,
                        recovered_from_maintenance=False,
                        status_persisted=None,
                        error_message=f"{safe_error}（平台库已置为迁移中，最终状态持久化未确认）",
                    )
                )
            else:
                results.append(
                    TenantMigrationResult(
                        tenant_id=row_tenant_id,
                        tenant_code=row_code,
                        database_name=row_db_name,
                        outcome=TenantMigrationOutcome.FAILED,
                        previous_revision=row_revision,
                        schema_revision=row_revision,
                        previous_lifecycle_status=row_lifecycle,
                        lifecycle_status=row_lifecycle,
                        migration_status=row_migration_status,
                        recovered_from_maintenance=False,
                        status_persisted=False,
                        error_message=f"{safe_error}（平台库状态未更新）",
                    )
                )

    return MigrateAllTenantsResult(results=tuple(results), skipped=tuple(skipped))


__all__ = [
    "MigrateAllTenantsResult",
    "SkippedTenantMigration",
    "TenantMigrationLifecycleError",
    "TenantMigrationOutcome",
    "TenantMigrationResult",
    "TenantNotFoundError",
    "migrate_all_tenants",
    "migrate_tenant",
    "tenant_migration_lock_key",
]
