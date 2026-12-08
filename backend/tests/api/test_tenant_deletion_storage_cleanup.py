"""删除租户后的磁盘目录清理：只在删库已确认（平台库提交 / Worker 删库成功）后显式执行。

清理拒绝符号链接逃逸，清理失败留下的孤儿目录由平台留存任务兜底。
"""

from __future__ import annotations

import asyncio
import inspect
import os
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.pool import NullPool

from app.core.config_store import ConfigStore, bind_config_store
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import SecretBox, generate_encryption_key
from app.core.security import hash_password
from app.db.platform.accounts import PlatformAccount, PlatformAccountStatus, PlatformAdmin, PlatformAdminStatus
from app.db.platform.approvals import (
    ApprovalAction,
    ApprovalMode,
    ApprovalScope,
    ApprovalStatus,
    HighRiskApproval,
)
from app.db.platform.audit import AuditActorType
from app.db.platform.plans import Plan, PlanStatus
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.platform.tenants import Tenant, TenantLifecycleStatus, TenantMigrationStatus
from app.modules.approvals.executors import ApprovalExecutionContext, get_approval_executor
from app.modules.approvals.service import approve_by_cli
from app.modules.audit.retention import run_platform_audit_retention
from app.modules.files import service as files_service
from app.modules.tenants.schemas import TenantDropDatabasePayload
from app.modules.tenants.service import delete_tenant_execute, execute_tenant_database_drop
from app.tasks.app import import_task_modules
from app.tenancy import (
    bind_migration_database_url,
    create_tenant_database,
    dispose_all_tenant_engines,
    get_tenant_schema_head,
    tenant_database_name,
)
from tests.conftest import temporary_platform_database


@dataclass(frozen=True, slots=True)
class _TenantDirs:
    main_dir: Path
    export_file: Path
    pending_dir: Path
    pending_file: Path

    def intact(self) -> bool:
        return self.export_file.is_file() and self.pending_file.is_file()

    def purged(self) -> bool:
        return not self.main_dir.exists() and not self.pending_dir.exists()


def _populate_tenant_dirs(storage_root: Path, tenant_id: UUID) -> _TenantDirs:
    main_dir = storage_root / "tenants" / str(tenant_id)
    export_file = main_dir / "export" / "2026" / "12" / f"{uuid4()}.xlsx"
    export_file.parent.mkdir(parents=True, exist_ok=True)
    export_file.write_bytes(b"sensitive tenant export payload")
    pending_dir = storage_root / "pending_cleanup" / "tenants" / str(tenant_id)
    pending_file = pending_dir / str(uuid4()) / "orphan.bin"
    pending_file.parent.mkdir(parents=True, exist_ok=True)
    pending_file.write_bytes(b"pending restore cleanup bytes")
    return _TenantDirs(main_dir, export_file, pending_dir, pending_file)


@dataclass(frozen=True, slots=True)
class _DeletionEnv:
    db_url: str
    factory: async_sessionmaker[AsyncSession]
    storage_root: Path
    actor_id: UUID
    plan_id: UUID
    now: datetime
    created_databases: list[str]

    async def create_disabled_tenant(self, *, with_database: bool = True) -> tuple[UUID, str, str]:
        tenant_id = uuid4()
        code = f"del{uuid4().hex[:6]}"
        database_name = tenant_database_name(code)
        if with_database:
            self.created_databases.append(database_name)
            await create_tenant_database(self.db_url, tenant_id=tenant_id, tenant_code=code)
        async with self.factory() as s, s.begin():
            s.add(
                Tenant(
                    id=tenant_id,
                    code=code,
                    name=f"待删租户{code}",
                    database_name=database_name,
                    plan_id=self.plan_id,
                    initiated_by_account_id=self.actor_id,
                    lifecycle_status=TenantLifecycleStatus.DISABLED,
                    migration_status=TenantMigrationStatus.COMPLETED,
                    schema_revision=get_tenant_schema_head(),
                    ready_at=self.now - timedelta(days=5),
                )
            )
        return tenant_id, code, database_name

    async def delete(self, s: AsyncSession, tenant_id: UUID, *, approval_id: UUID | None = None) -> dict[str, object]:
        return await delete_tenant_execute(
            s,
            tenant_id=tenant_id,
            approval_id=approval_id or uuid4(),
            actor_type=AuditActorType.ACCOUNT,
            actor_account_id=self.actor_id,
            now=self.now,
            migration_database_url=self.db_url,
        )


@asynccontextmanager
async def _deletion_env(db_url: str, storage_root: Path, created_databases: list[str]) -> AsyncGenerator[_DeletionEnv]:
    engine = create_platform_engine(db_url)
    factory = create_platform_session_factory(engine)
    actor_id, plan_id = uuid4(), uuid4()
    async with factory() as s, s.begin():
        s.add_all(
            [
                Plan(
                    id=plan_id,
                    code=f"plan_del_{uuid4().hex[:6]}",
                    name="删租户测试套餐",
                    max_users=10,
                    storage_quota_gb=5,
                    max_concurrent_tasks=2,
                    ai_monthly_token_quota=1000,
                    ai_requests_per_user_per_minute=5,
                    permission_codes=[],
                    status=PlanStatus.ENABLED,
                ),
                PlatformAccount(
                    id=actor_id,
                    username=f"del_adm_{uuid4().hex[:6]}",
                    display_name="删租户平台管理员",
                    email=f"del_{uuid4().hex[:6]}@example.com",
                    password_hash=hash_password("Passw0rd!Passw0rd"),
                    status=PlatformAccountStatus.ACTIVE,
                    password_change_required=False,
                ),
            ]
        )
        await s.flush()
        s.add(PlatformAdmin(account_id=actor_id, status=PlatformAdminStatus.ENABLED))
    try:
        yield _DeletionEnv(
            db_url=db_url,
            factory=factory,
            storage_root=storage_root,
            actor_id=actor_id,
            plan_id=plan_id,
            now=datetime.now(UTC),
            created_databases=created_databases,
        )
    finally:
        await dispose_all_tenant_engines()
        await engine.dispose()


def _run_in_env(platform_admin_url: str, tmp_path: Path, scenario: Callable[[_DeletionEnv], Awaitable[None]]) -> None:
    import_task_modules()
    storage_root = tmp_path / "files_data"
    storage_root.mkdir()
    created_databases: list[str] = []
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):

        async def _main() -> None:
            async with _deletion_env(db_url, storage_root, created_databases) as env:
                await scenario(env)

        try:
            asyncio.run(_main())
        finally:
            # 场景中途失败时残留的租户库由此兜底删除（成功路径已物理删库，IF EXISTS 无副作用）
            admin_engine = create_engine(db_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
            with admin_engine.connect() as conn:
                for name in created_databases:
                    conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
            admin_engine.dispose()


def _delete_tenant_context(env: _DeletionEnv, s: AsyncSession, tenant_id: UUID) -> ApprovalExecutionContext:
    approval = HighRiskApproval(id=uuid4(), payload={"tenant_id": str(tenant_id)})
    return ApprovalExecutionContext(
        approval=approval,
        platform_session=s,
        tenant_session=None,
        actor_type=AuditActorType.ACCOUNT,
        actor_account_id=env.actor_id,
        actor_employee_id=None,
        tenant_code=None,
        tenant_name=None,
        plan_permissions=frozenset(),
        publisher=None,
        engine_pool=None,
        now=env.now,
        storage_root=env.storage_root,
    )


# ── 删除流程不自动清理磁盘：只有删库确认后显式调用 ──


def test_delete_tenant_execute_takes_no_storage_root_so_it_cannot_touch_disk() -> None:
    assert "storage_root" not in inspect.signature(delete_tenant_execute).parameters


def test_worker_database_drop_requires_explicit_storage_root() -> None:
    parameter = inspect.signature(execute_tenant_database_drop).parameters["storage_root"]
    assert parameter.default is inspect.Parameter.empty


def test_rolled_back_delete_approval_never_purges_tenant_storage(platform_admin_url: str, tmp_path: Path) -> None:
    class _AbortOuterTxError(Exception):
        pass

    async def _scenario(env: _DeletionEnv) -> None:
        tenant_id, _code, _db = await env.create_disabled_tenant()
        dirs = _populate_tenant_dirs(env.storage_root, tenant_id)
        executor = get_approval_executor(ApprovalAction.DELETE_TENANT)
        registered: list[Callable[[], Awaitable[None]]] = []

        async def _execute_then_abort() -> None:
            async with env.factory() as s, s.begin():
                ctx = _delete_tenant_context(env, s, tenant_id)
                result = await executor(ctx)
                assert result["database_drop_mode"] == "immediate"
                registered.extend(ctx.post_commit_actions)
                assert dirs.intact()
                raise _AbortOuterTxError

        with pytest.raises(_AbortOuterTxError):
            await _execute_then_abort()
        # 外层事务回滚：清理动作只登记未执行，磁盘与租户行都保留
        assert len(registered) == 1
        assert dirs.intact()
        async with env.factory() as s:
            assert await s.get(Tenant, tenant_id) is not None

    _run_in_env(platform_admin_url, tmp_path, _scenario)


def test_committed_delete_approval_registers_purge_that_runs_after_commit(
    platform_admin_url: str, tmp_path: Path
) -> None:
    async def _scenario(env: _DeletionEnv) -> None:
        tenant_id, _code, _db = await env.create_disabled_tenant()
        dirs = _populate_tenant_dirs(env.storage_root, tenant_id)
        executor = get_approval_executor(ApprovalAction.DELETE_TENANT)
        async with env.factory() as s:
            async with s.begin():
                ctx = _delete_tenant_context(env, s, tenant_id)
                await executor(ctx)
            # 提交本身不触发任何清理：磁盘仍在，直到显式执行登记的提交后动作
            assert dirs.intact()
            for action in ctx.post_commit_actions:
                await action()
        assert dirs.purged()

    _run_in_env(platform_admin_url, tmp_path, _scenario)


def test_cli_approved_tenant_deletion_purges_storage_after_platform_commit(
    platform_admin_url: str, tmp_path: Path
) -> None:
    async def _scenario(env: _DeletionEnv) -> None:
        tenant_id, code, _db = await env.create_disabled_tenant()
        dirs = _populate_tenant_dirs(env.storage_root, tenant_id)
        approval_id = uuid4()
        async with env.factory() as s, s.begin():
            s.add(
                HighRiskApproval(
                    id=approval_id,
                    scope=ApprovalScope.PLATFORM.value,
                    action=ApprovalAction.DELETE_TENANT.value,
                    mode=ApprovalMode.PLATFORM_CLI_SINGLE.value,
                    status=ApprovalStatus.PENDING.value,
                    target_key=str(tenant_id),
                    payload={"tenant_id": str(tenant_id)},
                    target_snapshot={"tenant_id": str(tenant_id), "tenant_code": code, "tenant_name": code},
                    reason="租户已下线，申请彻底删除",
                    initiator_account_id=env.actor_id,
                    available_approver_count_at_creation=1,
                    created_at=env.now,
                    expires_at=env.now + timedelta(hours=24),
                )
            )
        with bind_migration_database_url(env.db_url):
            async with env.factory() as s:
                result = await approve_by_cli(
                    s,
                    approval_id=approval_id,
                    operator="ops",
                    reason="核实停用并准予删库",
                    storage_root=env.storage_root,
                    os_user="ops",
                    hostname="test-host",
                )
        assert result.status is ApprovalStatus.EXECUTED, result.failure_reason
        assert dirs.purged()
        async with env.factory() as s:
            assert await s.get(Tenant, tenant_id) is None

    _run_in_env(platform_admin_url, tmp_path, _scenario)


def test_deferred_drop_purges_storage_only_after_worker_drops_database(platform_admin_url: str, tmp_path: Path) -> None:
    async def _scenario(env: _DeletionEnv) -> None:
        tenant_id, code, database_name = await env.create_disabled_tenant()
        dirs = _populate_tenant_dirs(env.storage_root, tenant_id)
        approval_id = uuid4()
        with bind_migration_database_url(None):
            async with env.factory() as s, s.begin():
                result = await delete_tenant_execute(
                    s,
                    tenant_id=tenant_id,
                    approval_id=approval_id,
                    actor_type=AuditActorType.ACCOUNT,
                    actor_account_id=env.actor_id,
                    now=env.now,
                    migration_database_url=None,
                )
                assert result["database_drop_mode"] == "deferred_worker"
        # Web 事务已提交但物理库尚未删除：目录保持不动
        assert dirs.intact()

        await execute_tenant_database_drop(
            payload=TenantDropDatabasePayload(
                target_tenant_id=tenant_id,
                tenant_code=code,
                database_name=database_name,
                approval_id=approval_id,
            ),
            platform_session_factory=env.factory,
            migration_database_url=env.db_url,
            storage_root=env.storage_root,
        )
        assert dirs.purged()

    _run_in_env(platform_admin_url, tmp_path, _scenario)


# ── 符号链接逃逸与孤儿目录兜底 ──


def test_purge_refuses_tenant_dir_that_is_a_symlink(tmp_path: Path) -> None:
    outside_file = tmp_path / "outside_secret" / "keep_me.txt"
    outside_file.parent.mkdir()
    outside_file.write_text("must never be deleted", encoding="utf-8")
    tenant_id = uuid4()
    tenant_dir = tmp_path / "files_data" / "tenants" / str(tenant_id)
    tenant_dir.parent.mkdir(parents=True)
    tenant_dir.symlink_to(outside_file.parent, target_is_directory=True)

    with pytest.raises(AppError) as exc_info:
        files_service.purge_deleted_tenant_storage_dirs(tmp_path / "files_data", tenant_id=tenant_id)
    assert exc_info.value.code is ErrorCode.INTERNAL_ERROR
    assert exc_info.value.detail == {"reason": "symlink_detected"}
    assert outside_file.is_file()


def test_purge_refuses_tenant_dir_containing_a_symlink_until_it_is_removed(tmp_path: Path) -> None:
    outside_file = tmp_path / "outside_secret" / "keep_me.txt"
    outside_file.parent.mkdir()
    outside_file.write_text("must never be deleted", encoding="utf-8")
    storage_root = tmp_path / "files_data"
    tenant_id = uuid4()
    nested_dir = storage_root / "tenants" / str(tenant_id) / "export"
    nested_dir.mkdir(parents=True)
    (nested_dir / "escape_link").symlink_to(outside_file)

    with pytest.raises(AppError) as exc_info:
        files_service.purge_deleted_tenant_storage_dirs(storage_root, tenant_id=tenant_id)
    assert exc_info.value.detail == {"reason": "symlink_detected"}
    assert outside_file.is_file()

    (nested_dir / "escape_link").unlink()
    files_service.purge_deleted_tenant_storage_dirs(storage_root, tenant_id=tenant_id)
    assert not (storage_root / "tenants" / str(tenant_id)).exists()


def test_platform_retention_purges_orphan_tenant_dirs_older_than_24_hours(
    platform_admin_url: str, tmp_path: Path
) -> None:
    async def _scenario(env: _DeletionEnv) -> None:
        live_tenant_id, _code, _db = await env.create_disabled_tenant(with_database=False)
        old_orphan = _populate_tenant_dirs(env.storage_root, uuid4())
        fresh_orphan = _populate_tenant_dirs(env.storage_root, uuid4())
        live = _populate_tenant_dirs(env.storage_root, live_tenant_id)
        old_ts = (env.now - timedelta(hours=30)).timestamp()
        for path in (old_orphan.main_dir, old_orphan.pending_dir, live.main_dir):
            os.utime(path, (old_ts, old_ts))

        engine = create_platform_engine(env.db_url)
        store = ConfigStore(platform_engine=engine, secret_box=SecretBox(generate_encryption_key()), engine_pool=None)
        try:
            await store.load_platform_snapshot()
            with bind_config_store(store):
                result = await run_platform_audit_retention(env.factory, storage_root=env.storage_root, now=env.now)
        finally:
            await engine.dispose()
        assert result.orphan_tenant_dirs_deleted == 2
        assert old_orphan.purged()
        assert fresh_orphan.main_dir.is_dir()
        assert live.main_dir.is_dir()

    _run_in_env(platform_admin_url, tmp_path, _scenario)
