"""租户库逐库迁移执行器：平台库迁移咨询锁、版本记录、失败转维护中与单租户续跑（ADR 0006）。"""

import asyncio
import copy
import hashlib
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Final
from uuid import UUID

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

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
from app.tenancy.database import extract_url_secrets, format_safe_database_error
from app.tenancy.naming import build_tenant_database_url, parse_platform_database_url
from app.tenancy.routing import TenantEnginePool, dispose_tenant_engine, open_tenant_provisioning_session
from app.tenancy.schema_version import DEFAULT_ALEMBIC_INI, TENANT_ALEMBIC_SECTION

logger = logging.getLogger(__name__)

_MIGRATION_LOCK_NAMESPACE: Final[str] = "zghmvp:tenant_migration:"
_DEFAULT_SYSTEM_ACTOR_DESCRIPTION: Final[str] = "租户迁移执行器"
_MIGRATION_IN_PROGRESS_MESSAGE: Final[str] = "迁移进行中"


class TenantNotFoundError(LookupError):
    """平台库中未找到目标租户记录。"""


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
    error_message: str | None = None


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
    """将租户编号确定性映射为 64 位有符号整型 PostgreSQL 咨询锁键（与开通锁命名空间隔离）。"""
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
    if alembic_config is None:
        if not DEFAULT_ALEMBIC_INI.is_file():
            raise RuntimeError(f"未找到 Alembic 配置文件：{DEFAULT_ALEMBIC_INI}")
        resolved = Config(str(DEFAULT_ALEMBIC_INI), ini_section=TENANT_ALEMBIC_SECTION)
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
        resolved.file_config = copy.deepcopy(alembic_config.file_config)

    heads = ScriptDirectory.from_config(resolved).get_heads()
    if len(heads) != 1:
        raise RuntimeError(f"租户迁移树必须有且仅有一个 head，当前为：{', '.join(heads) or '无'}")
    return resolved, heads[0]


def _run_alembic_upgrade_sync(
    tenant_url: URL,
    expected_database_name: str,
    alembic_config: Config,
    expected_head: str,
) -> str:
    """在同步线程内执行真实 alembic upgrade head，并核对当前库名与升级后唯一版本号。"""
    sync_engine = create_engine(tenant_url, poolclass=NullPool, hide_parameters=True)
    try:
        with sync_engine.connect() as sync_conn:
            actual_db = sync_conn.execute(text("SELECT current_database()")).scalar_one()
            sync_conn.commit()
            if actual_db != expected_database_name:
                raise RuntimeError("租户库连接核对失败：当前连接的数据库与登记库名不一致")

            alembic_config.attributes["connection"] = sync_conn
            try:
                command.upgrade(alembic_config, "head")
            finally:
                alembic_config.attributes.pop("connection", None)

            revisions = [
                str(row[0]) for row in sync_conn.execute(text("SELECT version_num FROM alembic_version")).all()
            ]
            sync_conn.commit()

        if len(revisions) != 1:
            raise RuntimeError(f"迁移后版本核对失败：期望唯一版本 {expected_head}，实际读到 {len(revisions)} 条记录")
        if revisions[0] != expected_head:
            raise RuntimeError(f"迁移后版本核对失败：实际版本 {revisions[0]} 与目标 head {expected_head} 不一致")
        return revisions[0]
    finally:
        sync_engine.dispose()


async def migrate_tenant(
    tenant_id: UUID,
    *,
    platform_engine: AsyncEngine,
    alembic_config: Config | None = None,
    engine_pool: TenantEnginePool | None = None,
    actor_type: AuditActorType = AuditActorType.SYSTEM,
    actor_description: str | None = None,
    os_user: str | None = None,
    hostname: str | None = None,
) -> TenantMigrationResult:
    """对单个租户执行逐库迁移：取平台库咨询锁、核对库身份、升级到 head、记录版本/状态与审计。

    并发语义：采用非阻塞 pg_try_advisory_lock；若同一租户已有迁移在进行中，直接返回 IN_PROGRESS
    （error_message="迁移进行中"），绝不覆写正在迁移中的租户状态。
    """
    if not isinstance(tenant_id, UUID):
        raise TypeError("租户编号必须为 UUID")
    _validate_actor_params(actor_type=actor_type, os_user=os_user)

    isolated_cfg, expected_head = _clone_and_validate_alembic_config(alembic_config)
    platform_url = parse_platform_database_url(platform_engine.url)
    secrets_to_redact = extract_url_secrets(platform_url)
    lock_key = tenant_migration_lock_key(tenant_id)
    session_factory = create_platform_session_factory(platform_engine)

    # 独立 NullPool 连接持有会话级咨询锁，确保无论正常结束还是异常中断释放连接即释放锁
    lock_engine = create_async_engine(
        platform_url,
        isolation_level="AUTOCOMMIT",
        poolclass=NullPool,
        hide_parameters=True,
    )
    try:
        async with lock_engine.connect() as lock_conn:
            acquired = bool(
                (await lock_conn.execute(text("SELECT pg_try_advisory_lock(:key)"), {"key": lock_key})).scalar_one()
            )
            if not acquired:
                async with session_factory() as p_sess:
                    current = await p_sess.get(Tenant, tenant_id, populate_existing=True)
                    if current is None:
                        raise TenantNotFoundError(f"未找到租户（编号：{tenant_id}）")
                    logger.warning(
                        "租户迁移咨询锁已被占用，跳过重复执行",
                        extra={"tenant_id": str(tenant_id), "tenant_code": current.code},
                    )
                    return TenantMigrationResult(
                        tenant_id=current.id,
                        tenant_code=current.code,
                        database_name=current.database_name,
                        outcome=TenantMigrationOutcome.IN_PROGRESS,
                        previous_revision=current.schema_revision,
                        schema_revision=current.schema_revision,
                        previous_lifecycle_status=current.lifecycle_status,
                        lifecycle_status=current.lifecycle_status,
                        migration_status=current.migration_status,
                        error_message=_MIGRATION_IN_PROGRESS_MESSAGE,
                    )

            try:
                # 1. 读取租户记录并独立提交 migration_status = 'migrating'
                async with session_factory() as p_sess:
                    tenant = await p_sess.get(Tenant, tenant_id, populate_existing=True)
                    if tenant is None:
                        raise TenantNotFoundError(f"未找到租户（编号：{tenant_id}）")
                    tenant_code = tenant.code
                    database_name = tenant.database_name
                    previous_revision = tenant.schema_revision
                    previous_lifecycle = tenant.lifecycle_status

                    tenant.migration_status = TenantMigrationStatus.MIGRATING
                    tenant.migration_status_changed_at = datetime.now(UTC)
                    await p_sess.commit()

                # 2. 前置库身份核对（复用 S2-T4 开通/迁移专用连接）+ 执行真实 Alembic upgrade head
                try:
                    async with (
                        session_factory() as p_sess,
                        open_tenant_provisioning_session(
                            tenant_id,
                            platform_session=p_sess,
                            engine_pool=engine_pool,
                        ) as prov_sess,
                    ):
                        actual_db = (await prov_sess.execute(text("SELECT current_database()"))).scalar_one()
                        if actual_db != database_name:
                            raise RuntimeError("租户库连接核对失败：当前连接的数据库与登记库名不一致")

                    # 执行 DDL 前排空释放缓存引擎，避免残留连接或旧元数据缓存影响迁移
                    await dispose_tenant_engine(tenant_id, engine_pool=engine_pool)

                    tenant_url = build_tenant_database_url(platform_url, database_name)
                    migrated_revision = await asyncio.to_thread(
                        _run_alembic_upgrade_sync,
                        tenant_url,
                        database_name,
                        isolated_cfg,
                        expected_head,
                    )
                except Exception as exc:
                    safe_error = format_safe_database_error(
                        exc,
                        prefix="租户库迁移失败",
                        secrets_to_redact=secrets_to_redact,
                    )
                    logger.error(
                        "租户库迁移失败",
                        extra={
                            "tenant_id": str(tenant_id),
                            "tenant_code": tenant_code,
                            "database_name": database_name,
                            "error_type": type(exc).__name__,
                        },
                    )
                    await dispose_tenant_engine(tenant_id, engine_pool=engine_pool)

                    async with session_factory() as p_sess:
                        failed_tenant = await p_sess.get(Tenant, tenant_id, populate_existing=True)
                        if failed_tenant is None:
                            raise TenantNotFoundError(f"未找到租户（编号：{tenant_id}）") from None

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
                        await p_sess.commit()

                    return TenantMigrationResult(
                        tenant_id=tenant_id,
                        tenant_code=tenant_code,
                        database_name=database_name,
                        outcome=TenantMigrationOutcome.FAILED,
                        previous_revision=previous_revision,
                        schema_revision=preserved_revision,
                        previous_lifecycle_status=from_lifecycle,
                        lifecycle_status=to_lifecycle,
                        migration_status=TenantMigrationStatus.FAILED,
                        recovered_from_maintenance=False,
                        error_message=safe_error,
                    )

                # 3. 迁移成功：记录新版本与完成状态；维护中自动恢复已就绪并写入恢复审计
                async with session_factory() as p_sess:
                    succeeded_tenant = await p_sess.get(Tenant, tenant_id, populate_existing=True)
                    if succeeded_tenant is None:
                        raise TenantNotFoundError(f"未找到租户（编号：{tenant_id}）")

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
                    await p_sess.commit()

                await dispose_tenant_engine(tenant_id, engine_pool=engine_pool)
                logger.info(
                    "租户库迁移成功",
                    extra={
                        "tenant_id": str(tenant_id),
                        "tenant_code": tenant_code,
                        "database_name": database_name,
                        "schema_revision": migrated_revision,
                        "recovered_from_maintenance": recovered,
                    },
                )
                return TenantMigrationResult(
                    tenant_id=tenant_id,
                    tenant_code=tenant_code,
                    database_name=database_name,
                    outcome=TenantMigrationOutcome.SUCCEEDED,
                    previous_revision=previous_revision,
                    schema_revision=migrated_revision,
                    previous_lifecycle_status=previous_lifecycle,
                    lifecycle_status=final_lifecycle,
                    migration_status=TenantMigrationStatus.COMPLETED,
                    recovered_from_maintenance=recovered,
                    error_message=None,
                )
            finally:
                try:
                    await lock_conn.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": lock_key})
                except Exception:
                    # 连接关闭会自动释放会话级咨询锁
                    logger.warning(
                        "显式释放租户迁移咨询锁失败，将随连接关闭自动释放",
                        extra={"tenant_id": str(tenant_id)},
                    )
    finally:
        await lock_engine.dispose()


async def migrate_all_tenants(
    *,
    platform_engine: AsyncEngine,
    alembic_config: Config | None = None,
    engine_pool: TenantEnginePool | None = None,
    actor_type: AuditActorType = AuditActorType.SYSTEM,
    actor_description: str | None = None,
    os_user: str | None = None,
    hostname: str | None = None,
) -> MigrateAllTenantsResult:
    """按租户编码升序逐个迁移全部租户库：跳过开通中/开通失败，单个失败不中断其余租户。"""
    _validate_actor_params(actor_type=actor_type, os_user=os_user)
    # 提前校验 Alembic 配置单 head，避免进入逐库循环后才发现配置损坏
    _clone_and_validate_alembic_config(alembic_config)

    session_factory = create_platform_session_factory(platform_engine)
    async with session_factory() as p_sess:
        stmt = select(Tenant.id, Tenant.code, Tenant.lifecycle_status).order_by(Tenant.code)
        rows = (await p_sess.execute(stmt)).all()

    results: list[TenantMigrationResult] = []
    skipped: list[SkippedTenantMigration] = []

    for row_tenant_id, row_code, row_lifecycle in rows:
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

        try:
            result = await migrate_tenant(
                row_tenant_id,
                platform_engine=platform_engine,
                alembic_config=alembic_config,
                engine_pool=engine_pool,
                actor_type=actor_type,
                actor_description=actor_description,
                os_user=os_user,
                hostname=hostname,
            )
            results.append(result)
        except TenantNotFoundError:
            skipped.append(
                SkippedTenantMigration(
                    tenant_id=row_tenant_id,
                    tenant_code=row_code,
                    lifecycle_status=row_lifecycle,
                    reason="租户记录已不存在，已跳过",
                )
            )

    return MigrateAllTenantsResult(results=tuple(results), skipped=tuple(skipped))


__all__ = [
    "MigrateAllTenantsResult",
    "SkippedTenantMigration",
    "TenantMigrationOutcome",
    "TenantMigrationResult",
    "TenantNotFoundError",
    "migrate_all_tenants",
    "migrate_tenant",
    "tenant_migration_lock_key",
]
