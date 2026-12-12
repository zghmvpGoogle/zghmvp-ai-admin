"""租户库逐库迁移执行器：平台库迁移咨询锁、同进程 Alembic 互斥、行锁状态流转与单租户续跑（ADR 0006）。"""

import asyncio
import contextlib
import copy
import hashlib
import logging
import threading
from collections.abc import Coroutine
from dataclasses import dataclass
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
from app.auth.policy_version import PolicyChangePublisher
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


async def _await_uninterruptible[T](
    coro: Coroutine[object, object, T],
    *,
    cancel_sink: list[asyncio.CancelledError] | None = None,
) -> T:
    """等待关键收尾子任务自然完成：屏蔽外部取消并记录到 cancel_sink；若子任务自身被取消则立即传播，绝不死等。"""
    task = asyncio.ensure_future(coro)
    while True:
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            if task.cancelled():
                raise
            if cancel_sink is not None and not cancel_sink:
                cancel_sink.append(exc)
            continue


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
            await sync_permission_catalog(
                tenant_session,
                now=sync_now,
                publisher=publisher,
                tenant_id=tenant_id,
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
        stage_tracker=None,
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
    stage_tracker: _MigrationStageTracker | None,
) -> TenantMigrationResult:
    if not isinstance(tenant_id, UUID):
        raise TypeError("租户编号必须为 UUID")
    _validate_actor_params(actor_type=actor_type, os_user=os_user)

    isolated_cfg, expected_head = _clone_and_validate_alembic_config(alembic_config)
    platform_url = parse_platform_database_url(platform_engine.url)
    migration_url = resolve_migration_database_url(migration_database_url, platform_url=platform_url)
    lock_key = tenant_migration_lock_key(tenant_id)
    session_factory = create_platform_session_factory(platform_engine)

    commit_stage = _MigrationCommitStage.NONE

    async def _persist_failure(
        *,
        safe_error: str,
        previous_revision: str | None,
    ) -> TenantMigrationResult:
        nonlocal commit_stage
        async with session_factory() as p_sess:
            failed_tenant = await _lock_tenant_row(p_sess, tenant_id)
            from_lifecycle = failed_tenant.lifecycle_status
            failed_tenant.migration_status = TenantMigrationStatus.FAILED
            failed_tenant.migration_error = safe_error
            failed_tenant.migration_status_changed_at = datetime.now(UTC)

            # 仅 ready 转为 maintenance；disabled 保持 disabled；provisioning/failed 交由开通任务处理
            should_audit = False
            if from_lifecycle is TenantLifecycleStatus.READY:
                failed_tenant.lifecycle_status = TenantLifecycleStatus.MAINTENANCE
                should_audit = True
            elif from_lifecycle in (
                TenantLifecycleStatus.MAINTENANCE,
                TenantLifecycleStatus.DISABLED,
            ):
                should_audit = True

            to_lifecycle = failed_tenant.lifecycle_status
            preserved_revision = failed_tenant.schema_revision

            if should_audit:
                resolved_desc, actor_detail = _build_audit_actor_fields(
                    actor_type=actor_type,
                    actor_description=actor_description,
                    os_user=os_user,
                    hostname=hostname,
                )
                await record_platform_audit(
                    p_sess,
                    actor_type=actor_type,
                    actor_description=resolved_desc,
                    action=AuditAction.TENANT_MIGRATION_FAILED,
                    target_type="tenant",
                    target_id=failed_tenant.id,
                    outcome=AuditOutcome.ALLOWED,
                    detail={
                        "tenant_code": failed_tenant.code,
                        "database_name": failed_tenant.database_name,
                        "from_lifecycle_status": from_lifecycle.value,
                        "to_lifecycle_status": to_lifecycle.value,
                        "current_revision": preserved_revision,
                        "error_summary": safe_error,
                        **actor_detail,
                    },
                )
            persisted = TenantMigrationResult(
                tenant_id=failed_tenant.id,
                tenant_code=failed_tenant.code,
                database_name=failed_tenant.database_name,
                outcome=TenantMigrationOutcome.FAILED,
                previous_revision=previous_revision,
                schema_revision=preserved_revision,
                previous_lifecycle_status=from_lifecycle,
                lifecycle_status=to_lifecycle,
                migration_status=TenantMigrationStatus.FAILED,
                recovered_from_maintenance=False,
                status_persisted=True,
                error_message=safe_error,
            )
            await p_sess.commit()
            commit_stage = _MigrationCommitStage.FINAL_COMMITTED
            if stage_tracker is not None:
                stage_tracker.commit_stage = commit_stage
                stage_tracker.final_result = persisted
            return persisted

    async def _persist_success(
        *,
        migrated_revision: str,
        previous_revision: str | None,
    ) -> TenantMigrationResult:
        nonlocal commit_stage
        async with session_factory() as p_sess:
            succeeded_tenant = await _lock_tenant_row(p_sess, tenant_id)
            from_lifecycle = succeeded_tenant.lifecycle_status
            succeeded_tenant.schema_revision = migrated_revision
            succeeded_tenant.migration_status = TenantMigrationStatus.COMPLETED
            succeeded_tenant.migration_error = None
            succeeded_tenant.migration_status_changed_at = datetime.now(UTC)

            recovered = False
            if from_lifecycle is TenantLifecycleStatus.MAINTENANCE:
                succeeded_tenant.lifecycle_status = TenantLifecycleStatus.READY
                recovered = True
                resolved_desc, actor_detail = _build_audit_actor_fields(
                    actor_type=actor_type,
                    actor_description=actor_description,
                    os_user=os_user,
                    hostname=hostname,
                )
                await record_platform_audit(
                    p_sess,
                    actor_type=actor_type,
                    actor_description=resolved_desc,
                    action=AuditAction.TENANT_MIGRATION_RECOVERED,
                    target_type="tenant",
                    target_id=succeeded_tenant.id,
                    outcome=AuditOutcome.ALLOWED,
                    detail={
                        "tenant_code": succeeded_tenant.code,
                        "database_name": succeeded_tenant.database_name,
                        "from_lifecycle_status": from_lifecycle.value,
                        "to_lifecycle_status": TenantLifecycleStatus.READY.value,
                        "previous_revision": previous_revision,
                        "schema_revision": migrated_revision,
                        **actor_detail,
                    },
                )

            final_lifecycle = succeeded_tenant.lifecycle_status
            persisted = TenantMigrationResult(
                tenant_id=succeeded_tenant.id,
                tenant_code=succeeded_tenant.code,
                database_name=succeeded_tenant.database_name,
                outcome=TenantMigrationOutcome.SUCCEEDED,
                previous_revision=previous_revision,
                schema_revision=migrated_revision,
                previous_lifecycle_status=from_lifecycle,
                lifecycle_status=final_lifecycle,
                migration_status=TenantMigrationStatus.COMPLETED,
                recovered_from_maintenance=recovered,
                status_persisted=True,
                error_message=None,
            )
            await p_sess.commit()
            commit_stage = _MigrationCommitStage.FINAL_COMMITTED
            if stage_tracker is not None:
                stage_tracker.commit_stage = commit_stage
                stage_tracker.final_result = persisted
            return persisted

    # 独立 NullPool 连接持有会话级咨询锁，确保无论正常结束、异常还是取消收尾，最终必释放锁
    lock_engine = create_async_engine(
        platform_url,
        isolation_level="AUTOCOMMIT",
        poolclass=NullPool,
        hide_parameters=True,
    )
    lock_conn: AsyncConnection | None = None
    lock_acquired = False
    deferred_cancels: list[asyncio.CancelledError] = []
    final_result: TenantMigrationResult | None = None
    release_error: Exception | None = None
    unwinding_exc: BaseException | None = None
    try:
        lock_conn = await lock_engine.connect()
        lock_acquired = bool(
            (await lock_conn.execute(text("SELECT pg_try_advisory_lock(:key)"), {"key": lock_key})).scalar_one()
        )
        if not lock_acquired:
            async with session_factory() as p_sess:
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
            tenant_code = ""
            database_name = ""
            previous_revision: str | None = None
            cancel_flag = threading.Event()
            ddl_future: asyncio.Future[str] | None = None
            migrated_revision: str | None = None
            ddl_failure_error: str | None = None
            catalog_sync_started = False
            try:
                # 1. 行锁读取租户记录并独立提交 migration_status = 'migrating'；
                #    取消保护覆盖 commit 与 session 异步退出边界，一旦 commit 成功立即记录 MIGRATING_COMMITTED
                async with session_factory() as p_sess:
                    tenant = await _lock_tenant_row(p_sess, tenant_id)
                    if not allow_provisioning and tenant.lifecycle_status in {
                        TenantLifecycleStatus.PROVISIONING,
                        TenantLifecycleStatus.FAILED,
                    }:
                        status_label = (
                            "开通中" if tenant.lifecycle_status is TenantLifecycleStatus.PROVISIONING else "开通失败"
                        )
                        raise TenantMigrationLifecycleError(
                            f"租户处于「{status_label}」状态，尚未完成开通，禁止通过维护迁移执行"
                        )
                    tenant_code = tenant.code
                    database_name = tenant.database_name
                    previous_revision = tenant.schema_revision
                    # 租户迁移不能连接平台库，释放业务附件时由迁移器传入平台留存配置。
                    isolated_cfg.attributes["deleted_attachment_days"] = await read_platform_attachment_retention_days(
                        p_sess
                    )

                    tenant.migration_status = TenantMigrationStatus.MIGRATING
                    tenant.migration_status_changed_at = datetime.now(UTC)
                    await _await_uninterruptible(p_sess.commit(), cancel_sink=deferred_cancels)
                    commit_stage = _MigrationCommitStage.MIGRATING_COMMITTED
                    if stage_tracker is not None:
                        stage_tracker.commit_stage = commit_stage

                if deferred_cancels:
                    raise deferred_cancels[0]

                # 2. 前置库身份核对（租户路由专用连接）+ 同物理连接二次身份核对与真实 Alembic upgrade head
                await _precheck_tenant_database_connection(
                    tenant_id=tenant_id,
                    expected_database_name=database_name,
                    session_factory=session_factory,
                    engine_pool=engine_pool,
                )

                # 执行 DDL 前排空释放缓存引擎，避免残留连接或旧元数据缓存影响迁移
                try:
                    await dispose_tenant_engine(tenant_id, engine_pool=engine_pool)
                except Exception as exc:
                    raise _TenantDatabaseOperationError(
                        format_safe_database_error(exc, prefix="租户库迁移失败"),
                        failure_prefix="租户库迁移失败",
                    ) from exc

                tenant_url = build_tenant_database_url(migration_url, database_name)
                loop = asyncio.get_running_loop()
                ddl_future = loop.run_in_executor(
                    None,
                    _run_alembic_upgrade_sync,
                    tenant_url,
                    tenant_id,
                    database_name,
                    isolated_cfg,
                    expected_head,
                    cancel_flag,
                )
                try:
                    migrated_revision = await asyncio.shield(ddl_future)
                except Exception as exc:
                    raise _TenantDatabaseOperationError(
                        format_safe_database_error(exc, prefix="租户库迁移失败"),
                        failure_prefix="租户库迁移失败",
                    ) from exc

                # 2b. 非开通期迁移成功后同步权限目录并补齐 tenant_admin（失败按迁移失败处理，不推进 schema_revision）
                if not allow_provisioning:
                    catalog_sync_started = True
                    await _await_uninterruptible(
                        _sync_permission_catalog_after_migration(
                            tenant_id=tenant_id,
                            platform_engine=platform_engine,
                            session_factory=session_factory,
                            engine_pool=engine_pool,
                        ),
                        cancel_sink=deferred_cancels,
                    )
            except asyncio.CancelledError as cancel_exc:
                if not deferred_cancels:
                    deferred_cancels.append(cancel_exc)
                # 首笔 migrating 尚未提交时无需写回平台库，直接释放咨询锁并传播取消
                if commit_stage is _MigrationCommitStage.NONE:
                    raise

                # 已提交 migrating 后收到取消：必须等待同步 DDL 线程退出并回写确定状态后，再释放咨询锁并传播取消
                cancel_flag.set()
                if ddl_future is not None:
                    while not ddl_future.done():
                        try:
                            await asyncio.shield(ddl_future)
                        except asyncio.CancelledError:
                            if ddl_future.cancelled():
                                break
                            continue
                        except Exception:
                            break

                try:
                    await _await_uninterruptible(
                        _safe_dispose_tenant_engine(tenant_id, engine_pool=engine_pool),
                        cancel_sink=deferred_cancels,
                    )
                    if ddl_future is not None and not ddl_future.cancelled():
                        ddl_exc = ddl_future.exception()
                        if ddl_exc is None:
                            sync_cancel_failure_error: str | None = None
                            if not allow_provisioning:
                                try:
                                    await _await_uninterruptible(
                                        _sync_permission_catalog_after_migration(
                                            tenant_id=tenant_id,
                                            platform_engine=platform_engine,
                                            session_factory=session_factory,
                                            engine_pool=engine_pool,
                                        ),
                                        cancel_sink=deferred_cancels,
                                    )
                                except _TenantDatabaseOperationError as sync_exc:
                                    cause = sync_exc.__cause__ if sync_exc.__cause__ is not None else sync_exc
                                    sync_cancel_failure_error = sync_exc.safe_message
                                    logger.error(
                                        sync_exc.failure_prefix,
                                        extra={
                                            "tenant_id": str(tenant_id),
                                            "tenant_code": tenant_code,
                                            "database_name": database_name,
                                            "error_type": type(cause).__name__,
                                            "sqlstate": extract_pg_sqlstate(cause),
                                        },
                                    )
                                except Exception as sync_exc:
                                    if is_platform_unavailable_error(sync_exc):
                                        raise
                                    sync_cancel_failure_error = format_safe_database_error(
                                        sync_exc,
                                        prefix="租户权限目录同步失败",
                                    )
                                    logger.error(
                                        "租户权限目录同步失败",
                                        extra={
                                            "tenant_id": str(tenant_id),
                                            "tenant_code": tenant_code,
                                            "database_name": database_name,
                                            "error_type": type(sync_exc).__name__,
                                            "sqlstate": extract_pg_sqlstate(sync_exc),
                                        },
                                    )
                                finally:
                                    await _await_uninterruptible(
                                        _safe_dispose_tenant_engine(tenant_id, engine_pool=engine_pool),
                                        cancel_sink=deferred_cancels,
                                    )
                            if sync_cancel_failure_error is not None:
                                await _await_uninterruptible(
                                    _persist_failure(
                                        safe_error=sync_cancel_failure_error,
                                        previous_revision=previous_revision,
                                    ),
                                    cancel_sink=deferred_cancels,
                                )
                            else:
                                await _await_uninterruptible(
                                    _persist_success(
                                        migrated_revision=ddl_future.result(),
                                        previous_revision=previous_revision,
                                    ),
                                    cancel_sink=deferred_cancels,
                                )
                        elif isinstance(ddl_exc, _MigrationCancelledBeforeDdlError):
                            await _await_uninterruptible(
                                _persist_failure(
                                    safe_error=_CANCELLED_FAILURE_MESSAGE,
                                    previous_revision=previous_revision,
                                ),
                                cancel_sink=deferred_cancels,
                            )
                        else:
                            await _await_uninterruptible(
                                _persist_failure(
                                    safe_error=format_safe_database_error(ddl_exc, prefix="租户库迁移失败"),
                                    previous_revision=previous_revision,
                                ),
                                cancel_sink=deferred_cancels,
                            )
                    else:
                        await _await_uninterruptible(
                            _persist_failure(
                                safe_error=_CANCELLED_FAILURE_MESSAGE,
                                previous_revision=previous_revision,
                            ),
                            cancel_sink=deferred_cancels,
                        )
                except Exception as cleanup_exc:
                    logger.error(
                        "租户迁移取消收尾回写失败",
                        extra={
                            "tenant_id": str(tenant_id),
                            "tenant_code": tenant_code,
                            "error_type": type(cleanup_exc).__name__,
                            "sqlstate": extract_pg_sqlstate(cleanup_exc),
                        },
                    )
                raise
            except _TenantDatabaseOperationError as step_exc:
                cause = step_exc.__cause__ if step_exc.__cause__ is not None else step_exc
                ddl_failure_error = step_exc.safe_message
                logger.error(
                    step_exc.failure_prefix,
                    extra={
                        "tenant_id": str(tenant_id),
                        "tenant_code": tenant_code,
                        "database_name": database_name,
                        "error_type": type(cause).__name__,
                        "sqlstate": extract_pg_sqlstate(cause),
                    },
                )
            except Exception as exc:
                # 首笔 migrating 提交前的异常（如行锁超时、租户不存在）以及平台全局不可用故障（08*/57P*/53*）
                # 均直接向上抛出，绝不伪装成单租户迁移失败或写入虚假 tenant.migration_failed 审计
                if commit_stage is _MigrationCommitStage.NONE or is_platform_unavailable_error(exc):
                    raise
                failure_prefix = "租户权限目录同步失败" if catalog_sync_started else "租户库迁移失败"
                ddl_failure_error = format_safe_database_error(exc, prefix=failure_prefix)
                logger.error(
                    failure_prefix,
                    extra={
                        "tenant_id": str(tenant_id),
                        "tenant_code": tenant_code,
                        "database_name": database_name,
                        "error_type": type(exc).__name__,
                        "sqlstate": extract_pg_sqlstate(exc),
                    },
                )

            # 3. 最终状态写回全程受取消保护：等待行锁期间收到取消须完成提交后再解锁并传播 CancelledError
            if ddl_failure_error is not None:
                await _await_uninterruptible(
                    _safe_dispose_tenant_engine(tenant_id, engine_pool=engine_pool),
                    cancel_sink=deferred_cancels,
                )
                persisted_failure = await _await_uninterruptible(
                    _persist_failure(safe_error=ddl_failure_error, previous_revision=previous_revision),
                    cancel_sink=deferred_cancels,
                )
                final_result = persisted_failure
            else:
                assert migrated_revision is not None
                persisted_success = await _await_uninterruptible(
                    _persist_success(migrated_revision=migrated_revision, previous_revision=previous_revision),
                    cancel_sink=deferred_cancels,
                )

                # 成功收尾阶段清理缓存引擎失败绝不吞掉：保留已提交版本与状态，不写虚假迁移失败审计
                try:
                    await _await_uninterruptible(
                        dispose_tenant_engine(tenant_id, engine_pool=engine_pool),
                        cancel_sink=deferred_cancels,
                    )
                except Exception as dispose_exc:
                    safe_dispose_err = format_safe_database_error(
                        dispose_exc,
                        prefix="租户库迁移已完成但清理缓存连接池失败",
                    )
                    logger.error(
                        "租户库迁移已完成但清理缓存连接池失败",
                        extra={
                            "tenant_id": str(persisted_success.tenant_id),
                            "tenant_code": persisted_success.tenant_code,
                            "database_name": persisted_success.database_name,
                            "error_type": type(dispose_exc).__name__,
                            "sqlstate": extract_pg_sqlstate(dispose_exc),
                        },
                    )
                    final_result = TenantMigrationResult(
                        tenant_id=persisted_success.tenant_id,
                        tenant_code=persisted_success.tenant_code,
                        database_name=persisted_success.database_name,
                        outcome=TenantMigrationOutcome.FAILED,
                        previous_revision=persisted_success.previous_revision,
                        schema_revision=persisted_success.schema_revision,
                        previous_lifecycle_status=persisted_success.previous_lifecycle_status,
                        lifecycle_status=persisted_success.lifecycle_status,
                        migration_status=persisted_success.migration_status,
                        recovered_from_maintenance=persisted_success.recovered_from_maintenance,
                        status_persisted=True,
                        error_message=safe_dispose_err,
                    )
                else:
                    logger.info(
                        "租户库迁移成功",
                        extra={
                            "tenant_id": str(persisted_success.tenant_id),
                            "tenant_code": persisted_success.tenant_code,
                            "database_name": persisted_success.database_name,
                            "schema_revision": persisted_success.schema_revision,
                            "recovered_from_maintenance": persisted_success.recovered_from_maintenance,
                        },
                    )
                    final_result = persisted_success
    except BaseException as exc:
        unwinding_exc = exc
        raise
    finally:
        if lock_conn is not None:
            try:
                await _await_uninterruptible(
                    _release_lock_connection(
                        lock_conn,
                        lock_key=lock_key if lock_acquired else None,
                        tenant_id=tenant_id,
                    ),
                    cancel_sink=deferred_cancels,
                )
            except Exception as exc:
                release_error = exc
        try:
            await _await_uninterruptible(lock_engine.dispose(), cancel_sink=deferred_cancels)
        except Exception as exc:
            if release_error is None:
                release_error = exc

        # 外部取消具有最高优先级：若写回或释放阶段已收到调用者取消，即便随后叠加 lock_timeout 等普通异常，
        # 也须先记录脱敏诊断并在完成解锁后优先重新抛出 CancelledError，防止批量入口继续启动下一租户
        if deferred_cancels and not isinstance(unwinding_exc, asyncio.CancelledError):
            if unwinding_exc is not None:
                logger.error(
                    "租户迁移在取消收尾期间发生异常，已完成解锁并优先传播取消信号",
                    extra={
                        "tenant_id": str(tenant_id),
                        "error_type": type(unwinding_exc).__name__,
                        "sqlstate": extract_pg_sqlstate(unwinding_exc),
                    },
                )
            raise deferred_cancels[0]

    if release_error is not None:
        if is_platform_unavailable_error(release_error):
            raise release_error
        assert final_result is not None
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
        return TenantMigrationResult(
            tenant_id=final_result.tenant_id,
            tenant_code=final_result.tenant_code,
            database_name=final_result.database_name,
            outcome=TenantMigrationOutcome.FAILED,
            previous_revision=final_result.previous_revision,
            schema_revision=final_result.schema_revision,
            previous_lifecycle_status=final_result.previous_lifecycle_status,
            lifecycle_status=final_result.lifecycle_status,
            migration_status=final_result.migration_status,
            recovered_from_maintenance=final_result.recovered_from_maintenance,
            status_persisted=persisted_flag,
            error_message=safe_release_err,
        )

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
                    TenantMigrationResult(
                        tenant_id=persisted.tenant_id,
                        tenant_code=persisted.tenant_code,
                        database_name=persisted.database_name,
                        outcome=TenantMigrationOutcome.FAILED,
                        previous_revision=persisted.previous_revision,
                        schema_revision=persisted.schema_revision,
                        previous_lifecycle_status=persisted.previous_lifecycle_status,
                        lifecycle_status=persisted.lifecycle_status,
                        migration_status=persisted.migration_status,
                        recovered_from_maintenance=persisted.recovered_from_maintenance,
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
