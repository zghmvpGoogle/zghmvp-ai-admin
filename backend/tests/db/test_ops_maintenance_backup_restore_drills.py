"""运维真实 PostgreSQL 18 演练测试（B1 维护迁移、B2 冷备回滚、B3 每日备份告警、B4 单租户 11 步恢复）。"""

import asyncio
import contextlib
import hashlib
import json
import os
import secrets
import shutil
import socket
import subprocess
from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine, select, text
from sqlalchemy.pool import NullPool

from app.auth.policy_version import advance_policy_version_at_least, read_policy_version
from app.core.config_store import (
    ConfigStore,
    advance_tenant_config_version_at_least,
    bind_config_store,
    read_tenant_config_version,
)
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import SecretBox
from app.core.security import hash_password
from app.core.settings import AppEnv, FileDeliveryMode, Settings
from app.core.task_types import TaskStatus, TaskVisibility
from app.db.platform.accounts import PlatformAccount, PlatformAccountStatus, PlatformAdmin, PlatformAdminStatus
from app.db.platform.audit import AuditAction, PlatformAuditLog
from app.db.platform.ops import OpsAlert, TenantRestoreRun, TenantRestoreStatus
from app.db.platform.plans import Plan, PlanStatus
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.platform.task_dispatches import TaskDispatch
from app.db.platform.tenants import (
    Tenant,
    TenantLifecycleStatus,
    TenantMembership,
    TenantMembershipStatus,
    TenantMigrationStatus,
)
from app.db.tenant.departments import Department
from app.db.tenant.employees import Employee, EmployeeType
from app.db.tenant.files import FileCategory, FileStatus, StoredFile, TenantStorageUsage
from app.db.tenant.outbox import TenantOutbox
from app.main import create_app
from app.modules.files.storage import StorageNamespace, build_storage_key, resolve_storage_path
from app.modules.ops.maintenance import (
    EXIT_OK,
    EXIT_PLATFORM_MIGRATE_FAILED,
    EXIT_POST_MIGRATE_ERROR,
    EXIT_TENANT_MIGRATE_FAILED,
    MaintenanceUpgradeResult,
    run_daily_backup,
    run_maintenance_preflight,
    run_maintenance_upgrade,
    run_rollback_platform,
)
from app.modules.ops.restore import (
    RESTORE_STEPS,
    TenantRestoreError,
    run_tenant_restore,
    run_tenant_restore_cleanup,
)
from app.modules.ops.service import run_health_sweep
from app.ops.health import ComponentHealthStatus
from app.tasks.task_center import prepare_tenant_task_retry
from app.tenancy import (
    TenantEnginePool,
    TenantMigrationOutcome,
    dispose_all_tenant_engines,
    migrate_tenant,
    open_tenant_provisioning_session,
    tenant_database_name,
)
from app.tenancy.backup import (
    dump_database,
    find_pg_tool,
    load_and_verify_dump_manifest,
    read_database_alembic_revision,
)
from app.tenancy.migration_engine import bind_migration_database_url
from app.tenancy.naming import build_tenant_database_url, tenant_identity_marker
from app.tenancy.schema_version import (
    DEFAULT_ALEMBIC_INI,
    get_platform_schema_head,
    get_tenant_schema_head,
)
from tests.conftest import (
    BACKEND_DIR,
    TEST_CONFIG_ENCRYPTION_KEY,
    temporary_platform_database,
)


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _drop_databases_force(admin_url: str, db_names: list[str]) -> None:
    if not db_names:
        return
    eng = create_engine(admin_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
    try:
        with eng.connect() as conn:
            for name in db_names:
                conn.execute(text(f"DROP DATABASE IF EXISTS {_quote_ident(name)} WITH (FORCE)"))
    finally:
        eng.dispose()


def _create_and_migrate_tenant_db(
    admin_url: str,
    *,
    platform_url: str,
    tenant_id: UUID,
    database_name: str,
) -> str:
    """在真实 PG 18 创建租户库、写入身份注释并执行 tenant 迁移至 head。"""
    from alembic import command
    from alembic.config import Config

    eng = create_engine(admin_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
    try:
        with eng.connect() as conn:
            conn.execute(text(f"CREATE DATABASE {_quote_ident(database_name)}"))
            marker = tenant_identity_marker(tenant_id).replace("'", "''")
            conn.execute(text(f"COMMENT ON DATABASE {_quote_ident(database_name)} IS '{marker}'"))
    finally:
        eng.dispose()

    tenant_url = build_tenant_database_url(platform_url, database_name)
    t_eng = create_engine(tenant_url, poolclass=NullPool)
    try:
        with t_eng.connect() as conn:
            cfg = Config(str(DEFAULT_ALEMBIC_INI), ini_section="tenant")
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, "head")
    finally:
        t_eng.dispose()
    return tenant_url.render_as_string(hide_password=False)


def _copy_alembic_tree(tmp_path: Path) -> tuple[Path, Path, Path]:
    """复制 alembic.ini 与 migrations/ 到临时目录，用于安全注入测试迁移修订。"""
    work_dir = tmp_path / f"alembic_work_{uuid4().hex[:6]}"
    work_dir.mkdir(parents=True, exist_ok=True)
    shutil.copytree(BACKEND_DIR / "migrations", work_dir / "migrations")
    raw_ini = (BACKEND_DIR / "alembic.ini").read_text(encoding="utf-8")
    patched_ini = raw_ini.replace(
        "script_location = %(here)s/migrations/platform",
        f"script_location = {(work_dir / 'migrations' / 'platform').resolve()}",
    ).replace(
        "script_location = %(here)s/migrations/tenant",
        f"script_location = {(work_dir / 'migrations' / 'tenant').resolve()}",
    )
    ini_path = work_dir / "alembic.ini"
    ini_path.write_text(patched_ini, encoding="utf-8")
    return ini_path, work_dir / "migrations" / "platform" / "versions", work_dir / "migrations" / "tenant" / "versions"


async def _seed_plan_and_two_tenants(
    platform_url: str,
    admin_url: str,
    *,
    code_a: str,
    code_b: str,
    created_dbs: list[str],
) -> tuple[Tenant, Tenant]:
    engine = create_platform_engine(platform_url)
    factory = create_platform_session_factory(engine)
    try:
        async with factory() as sess, sess.begin():
            initiator = PlatformAccount(
                username=f"seeder_{uuid4().hex[:8]}",
                display_name="演练建户人",
                email=f"seeder_{uuid4().hex[:8]}@example.com",
                password_hash=hash_password("SeedInit#2026!"),
                status=PlatformAccountStatus.ACTIVE,
                password_change_required=False,
            )
            sess.add(initiator)
            await sess.flush()

            plan = Plan(
                code=f"plan_{uuid4().hex[:6]}",
                name="标准版",
                status=PlanStatus.ENABLED,
                permission_codes=[],
                max_users=100,
                storage_quota_gb=10,
                max_concurrent_tasks=5,
                ai_monthly_token_quota=1_000_000,
                ai_requests_per_user_per_minute=10,
            )
            sess.add(plan)
            await sess.flush()

            tid_a = uuid4()
            tid_b = uuid4()
            uniq_a = f"{code_a}_{uuid4().hex[:6]}"
            uniq_b = f"{code_b}_{uuid4().hex[:6]}"
            db_a = tenant_database_name(uniq_a)
            db_b = tenant_database_name(uniq_b)
            created_dbs.extend([db_a, db_b])
            _create_and_migrate_tenant_db(admin_url, platform_url=platform_url, tenant_id=tid_a, database_name=db_a)
            _create_and_migrate_tenant_db(admin_url, platform_url=platform_url, tenant_id=tid_b, database_name=db_b)
            ten_head = get_tenant_schema_head()

            tenant_a = Tenant(
                id=tid_a,
                code=uniq_a,
                name=f"租户{code_a}",
                plan_id=plan.id,
                database_name=db_a,
                schema_revision=ten_head,
                lifecycle_status=TenantLifecycleStatus.READY,
                migration_status=TenantMigrationStatus.COMPLETED,
                initiated_by_account_id=initiator.id,
            )
            tenant_b = Tenant(
                id=tid_b,
                code=uniq_b,
                name=f"租户{code_b}",
                plan_id=plan.id,
                database_name=db_b,
                schema_revision=ten_head,
                lifecycle_status=TenantLifecycleStatus.READY,
                migration_status=TenantMigrationStatus.COMPLETED,
                initiated_by_account_id=initiator.id,
            )
            sess.add_all([tenant_a, tenant_b])
            await sess.flush()
            sess.expunge_all()
            return tenant_a, tenant_b
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# B1 & B2：维护窗口预检、平台迁移失败退出码 2、第二租户失败退出码 3 与续跑、冷备与平台回滚
# ---------------------------------------------------------------------------


def test_b1_b2_maintenance_upgrade_failure_isolation_recovery_and_platform_rollback(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """B1 + B2：平台迁移失败退码 2、第二租户失败退码 3 与续跑恢复、冷备 SHA-256 与平台回滚一致。"""
    created_dbs: list[str] = []
    backup_root = tmp_path / "backups"
    backup_root.mkdir()

    with temporary_platform_database(platform_admin_url) as (plat_db, platform_url):
        try:
            tenant_a, tenant_b = asyncio.run(
                _seed_plan_and_two_tenants(
                    platform_url,
                    platform_admin_url,
                    code_a="alpha",
                    code_b="beta",
                    created_dbs=created_dbs,
                )
            )
            orig_plat_rev = get_platform_schema_head()
            orig_ten_rev = get_tenant_schema_head()

            # 0. 只读 preflight 通过
            preflight = asyncio.run(
                run_maintenance_preflight(
                    platform_database_url=platform_url,
                    migration_database_url=platform_url,
                    backup_root=backup_root,
                    release_tag="v1.0.0-drill",
                    min_space_overhead_bytes=0,
                )
            )
            assert preflight.ok is True, preflight.errors
            assert preflight.pg_major_version == 18
            assert preflight.lock_free is True
            assert len(preflight.tenant_plans) == 2

            # 1. B1a：注入失败的平台迁移修订 -> 退出码 2，平台库版本回滚不变，租户库零触碰
            ini_plat_fail, plat_vers_fail, _ = _copy_alembic_tree(tmp_path)
            (plat_vers_fail / "20261207_999999999901_fail_platform.py").write_text(
                f'''"""注入平台迁移失败测试。"""
from alembic import op
revision = "999999999901"
down_revision = "{orig_plat_rev}"
branch_labels = None
depends_on = None
def upgrade() -> None:
    op.execute("CREATE TABLE should_rollback_probe (id int)")
    op.execute("SELECT 1 / 0")
def downgrade() -> None:
    pass
''',
                encoding="utf-8",
            )
            res_plat_fail = asyncio.run(
                run_maintenance_upgrade(
                    platform_database_url=platform_url,
                    migration_database_url=platform_url,
                    backup_root=backup_root,
                    release_tag="v1.0.1-platfail",
                    alembic_ini=ini_plat_fail,
                )
            )
            assert res_plat_fail.exit_code == EXIT_PLATFORM_MIGRATE_FAILED
            assert (res_plat_fail.run_dir / "run.json").is_file()
            # 平台库修订号与表结构单事务回滚不变
            assert read_database_alembic_revision(platform_url, database_name=plat_db) == orig_plat_rev
            assert read_database_alembic_revision(platform_url, database_name=tenant_a.database_name) == orig_ten_rev
            assert read_database_alembic_revision(platform_url, database_name=tenant_b.database_name) == orig_ten_rev

            # 2. B2：校验冷备清单 SHA-256，并在平台库制造变更后执行 rollback-platform 恢复到冷备状态
            plat_dump = res_plat_fail.run_dir / "platform.dump"
            manifest = load_and_verify_dump_manifest(plat_dump)
            assert manifest.database_name == plat_db
            assert manifest.schema_revision == orig_plat_rev
            assert manifest.pg_major_version == 18
            assert manifest.size_bytes == plat_dump.stat().st_size

            # 在平台库插入一条冷备后才存在的账号
            async def _insert_post_backup_account() -> str:
                eng = create_platform_engine(platform_url)
                fac = create_platform_session_factory(eng)
                try:
                    async with fac() as s, s.begin():
                        s.add(
                            PlatformAccount(
                                username="post_cold_backup_marker",
                                display_name="冷备后标记",
                                email="marker@example.com",
                                password_hash=hash_password("TempPass#2026!"),
                                status=PlatformAccountStatus.ACTIVE,
                                password_change_required=False,
                            )
                        )
                    return "post_cold_backup_marker"
                finally:
                    await eng.dispose()

            marker_username = asyncio.run(_insert_post_backup_account())
            rollback_res = asyncio.run(
                run_rollback_platform(
                    platform_database_url=platform_url,
                    migration_database_url=platform_url,
                    backup_root=backup_root,
                    run_id=res_plat_fail.run_id,
                )
            )
            created_dbs.append(rollback_res.preserved_database_name)
            assert rollback_res.restored_revision == orig_plat_rev

            async def _verify_rollback_state() -> None:
                eng = create_platform_engine(platform_url)
                fac = create_platform_session_factory(eng)
                try:
                    async with fac() as s:
                        marker = (
                            await s.execute(select(PlatformAccount).where(PlatformAccount.username == marker_username))
                        ).scalar_one_or_none()
                        assert marker is None, "回滚后冷备之后写入的数据必须消失"
                        audits = (
                            (
                                await s.execute(
                                    select(PlatformAuditLog.action).where(
                                        PlatformAuditLog.action == AuditAction.MAINTENANCE_PLATFORM_ROLLED_BACK.value
                                    )
                                )
                            )
                            .scalars()
                            .all()
                        )
                        assert len(audits) == 1
                finally:
                    await eng.dispose()

            asyncio.run(_verify_rollback_state())

            # 3. B1b：注入仅对第二租户 beta 失败的租户迁移修订 -> 退码 3；alpha 就绪、beta 维护中；修复后续跑恢复
            ini_ten_fail, _, ten_vers_fail = _copy_alembic_tree(tmp_path)
            ten_rev_file = ten_vers_fail / "20261207_999999999902_beta_only_fail.py"
            ten_rev_file.write_text(
                f'''"""注入第二租户迁移失败测试。"""
from alembic import op
revision = "999999999902"
down_revision = "{orig_ten_rev}"
branch_labels = None
depends_on = None
def upgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
            IF current_database() = '{tenant_b.database_name}' THEN
                RAISE EXCEPTION 'simulated beta tenant migration failure';
            END IF;
        END $$;
        """
    )
def downgrade() -> None:
    pass
''',
                encoding="utf-8",
            )
            res_ten_fail = asyncio.run(
                run_maintenance_upgrade(
                    platform_database_url=platform_url,
                    migration_database_url=platform_url,
                    backup_root=backup_root,
                    release_tag="v1.0.2-tenfail",
                    alembic_ini=ini_ten_fail,
                )
            )
            assert res_ten_fail.exit_code == EXIT_TENANT_MIGRATE_FAILED
            assert res_ten_fail.failed_tenant_codes == (tenant_b.code,)
            partial = json.loads((res_ten_fail.run_dir / "run.json").read_text(encoding="utf-8"))
            assert partial["steps"]["migrate_tenants"]["tenant_issues"] == [
                {
                    "tenant_code": tenant_b.code,
                    "outcome": "failed",
                    "status_persisted": True,
                    "migration_status": "failed",
                    "lifecycle_status": "maintenance",
                },
            ]
            assert read_database_alembic_revision(platform_url, database_name=tenant_a.database_name) == "999999999902"
            assert read_database_alembic_revision(platform_url, database_name=tenant_b.database_name) == orig_ten_rev

            # 核对平台租户状态：alpha=READY，beta=MAINTENANCE & FAILED
            async def _check_and_recover_beta() -> None:
                eng = create_platform_engine(platform_url)
                fac = create_platform_session_factory(eng)
                try:
                    async with fac() as s:
                        ta = await s.get(Tenant, tenant_a.id)
                        tb = await s.get(Tenant, tenant_b.id)
                        assert ta is not None
                        assert ta.lifecycle_status == TenantLifecycleStatus.READY
                        assert tb is not None
                        assert tb.lifecycle_status == TenantLifecycleStatus.MAINTENANCE
                        assert tb.migration_status == TenantMigrationStatus.FAILED

                    # 修复失败修订后单独续跑 beta
                    ten_rev_file.write_text(
                        f'''"""修复后的第二租户迁移修订。"""
from alembic import op
revision = "999999999902"
down_revision = "{orig_ten_rev}"
branch_labels = None
depends_on = None
def upgrade() -> None:
    op.execute("SELECT 1")
def downgrade() -> None:
    pass
''',
                        encoding="utf-8",
                    )
                    from alembic.config import Config

                    cfg = Config(str(ini_ten_fail), ini_section="tenant")
                    with bind_migration_database_url(platform_url):
                        recovered = await migrate_tenant(
                            tenant_b.id,
                            platform_engine=eng,
                            migration_database_url=platform_url,
                            alembic_config=cfg,
                            os_user="ops_tester",
                            hostname="drill-host",
                        )
                    assert recovered.outcome is TenantMigrationOutcome.SUCCEEDED

                    async with fac() as s:
                        tb2 = await s.get(Tenant, tenant_b.id)
                        assert tb2 is not None
                        assert tb2.lifecycle_status == TenantLifecycleStatus.READY
                        assert tb2.migration_status == TenantMigrationStatus.COMPLETED
                        rec_audits = (
                            (
                                await s.execute(
                                    select(PlatformAuditLog.action).where(
                                        PlatformAuditLog.action == AuditAction.TENANT_MIGRATION_RECOVERED.value
                                    )
                                )
                            )
                            .scalars()
                            .all()
                        )
                        assert len(rec_audits) == 1
                finally:
                    await eng.dispose()

            asyncio.run(_check_and_recover_beta())
            assert read_database_alembic_revision(platform_url, database_name=tenant_b.database_name) == "999999999902"

            # 无待迁移修订时再执行完整 upgrade 应退出码 0 并写 maintenance.upgrade_completed 审计
            res_ok = asyncio.run(
                run_maintenance_upgrade(
                    platform_database_url=platform_url,
                    migration_database_url=platform_url,
                    backup_root=backup_root,
                    release_tag="v1.0.2-tenfail",
                    alembic_ini=ini_ten_fail,
                )
            )
            assert res_ok.exit_code == EXIT_OK
        finally:
            _drop_databases_force(platform_admin_url, created_dbs)


# ---------------------------------------------------------------------------
# B3：ops.daily_backup（pg_basebackup + pg_verifybackup + 逐库导出 + 留存清理 + >26h 告警）
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def _b3_pg18_admin_url(*, tmp_path: Path, wal_dir: Path) -> Generator[str]:
    """为 B3 演练拉起独立临时 PG 18 实例（启用真实 WAL 归档与 replication 访问），与宿主库大小和 CI pg_hba 解耦。"""
    initdb_bin = find_pg_tool("initdb", expected_major=18)
    pg_ctl_bin = find_pg_tool("pg_ctl", expected_major=18)
    pgdata = tmp_path / "ephemeral_pg18_data"
    sock_dir = tmp_path / "ephemeral_pg18_sock"
    sock_dir.mkdir(parents=True, exist_ok=True)
    wal_dir.mkdir(parents=True, exist_ok=True)
    log_file = tmp_path / "ephemeral_pg18.log"

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = int(s.getsockname()[1])

    pg_env = {**os.environ, "LC_ALL": "C"}
    subprocess.run(
        [initdb_bin, "-D", str(pgdata), "-U", "postgres", "--auth=trust", "--encoding=UTF8", "--no-locale"],
        check=True,
        capture_output=True,
        text=True,
        env=pg_env,
    )
    (pgdata / "postgresql.auto.conf").write_text(
        "\n".join(
            [
                f"port = {port}",
                "listen_addresses = '127.0.0.1'",
                "unix_socket_directories = ''",
                "wal_level = replica",
                "max_wal_senders = 3",
                "archive_mode = on",
                f"archive_command = 'cp %p \"{wal_dir}/%f\"'",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    subprocess.run(
        [pg_ctl_bin, "-D", str(pgdata), "-l", str(log_file), "-w", "start"],
        check=True,
        capture_output=True,
        text=True,
        env=pg_env,
    )
    try:
        yield f"postgresql+psycopg://postgres@127.0.0.1:{port}/postgres"
    finally:
        subprocess.run(
            [pg_ctl_bin, "-D", str(pgdata), "-m", "immediate", "-w", "stop"],
            check=False,
            capture_output=True,
            text=True,
            env=pg_env,
        )


def test_b3_daily_backup_verify_retention_pruning_and_stale_backup_alert(
    tmp_path: Path,
) -> None:
    """B3：每日备份 pg_verifybackup、逐库导出清单、retention.backup_days 留存清理与超 26 小时告警。"""
    created_dbs: list[str] = []
    files_dir = tmp_path / "files"
    files_dir.mkdir()
    backup_root = tmp_path / "backups"
    backup_root.mkdir()
    wal_dir = backup_root / "wal"

    with (
        _b3_pg18_admin_url(tmp_path=tmp_path, wal_dir=wal_dir) as b3_admin_url,
        temporary_platform_database(b3_admin_url) as (_plat_db, platform_url),
    ):
        try:
            tenant_a, _tenant_b = asyncio.run(
                _seed_plan_and_two_tenants(
                    platform_url,
                    b3_admin_url,
                    code_a="bakalpha",
                    code_b="bakbeta",
                    created_dbs=created_dbs,
                )
            )
            now_dt = datetime(2026, 12, 6, 3, 30, 0, tzinfo=UTC)

            # 预先放置过期目录（>30天）与保护期内目录（10天前，绝不早于 14 天清理）
            expired_base = backup_root / "base" / "20200101"
            expired_dumps = backup_root / "dumps" / "20200101"
            expired_maint = backup_root / "maintenance" / "20200101T000000Z_old"
            recent_base = backup_root / "base" / "20261126"
            for d in (expired_base, expired_dumps, expired_maint, recent_base):
                d.mkdir(parents=True)
                (d / "stub.txt").write_text("x", encoding="utf-8")

            async def _run_b3() -> None:
                eng = create_platform_engine(platform_url)
                fac = create_platform_session_factory(eng)
                cfg_store = ConfigStore(
                    platform_engine=eng,
                    secret_box=SecretBox(TEST_CONFIG_ENCRYPTION_KEY),
                    engine_pool=None,
                )
                try:
                    await cfg_store.load_platform_snapshot()
                    async with fac() as s, s.begin():
                        acc = PlatformAccount(
                            username="b3_admin",
                            display_name="备份管理员",
                            email="b3@example.com",
                            password_hash=hash_password("B3Admin#2026!"),
                            status=PlatformAccountStatus.ACTIVE,
                            password_change_required=False,
                        )
                        s.add(acc)
                        await s.flush()
                        s.add(PlatformAdmin(account_id=acc.id, status=PlatformAdminStatus.ENABLED))

                    with bind_config_store(cfg_store), bind_migration_database_url(platform_url):
                        res = await run_daily_backup(
                            platform_database_url=platform_url,
                            migration_database_url=platform_url,
                            backup_root=backup_root,
                            now=now_dt,
                        )
                        assert res.base_backup_verified is True
                        assert (res.base_dir / "base.tar.gz").is_file()
                        assert (res.base_dir / "backup_manifest").is_file()
                        assert (res.base_dir / "verified.json").is_file()
                        assert res.dump_count == 3  # 平台库 + 2 租户库
                        # 验证租户导出清单可直接通过 SHA-256 校验
                        t_manifest = load_and_verify_dump_manifest(res.dumps_dir / f"tenant_{tenant_a.code}.dump")
                        assert t_manifest.tenant_code == tenant_a.code
                        assert t_manifest.pg_major_version == 18

                        # 过期目录已清理，10 天前保护期内目录保留
                        assert not expired_base.exists()
                        assert not expired_dumps.exists()
                        assert not expired_maint.exists()
                        assert recent_base.exists()
                        assert res.pruned_backup_count == 3

                        # 备份审计落盘
                        async with fac() as s:
                            audits = (
                                (
                                    await s.execute(
                                        select(PlatformAuditLog.action).where(
                                            PlatformAuditLog.action == AuditAction.OPS_BACKUP_COMPLETED.value
                                        )
                                    )
                                )
                                .scalars()
                                .all()
                            )
                            assert len(audits) == 1

                        # 人为将 verified.json 完成时间回拨 28 小时 -> health_sweep 必须触发 backup_age critical 告警
                        stale_time = now_dt - timedelta(hours=28)
                        (res.base_dir / "verified.json").write_text(
                            json.dumps(
                                {
                                    "verified": True,
                                    "backup_date": res.backup_date,
                                    "completed_at": stale_time.isoformat(),
                                }
                            ),
                            encoding="utf-8",
                        )
                        report, sweep = await run_health_sweep(
                            fac,
                            platform_database_url=platform_url,
                            file_storage_root=files_dir,
                            backup_root=backup_root,
                            now=now_dt,
                        )
                        backup_comp = next(c for c in report.components if c.key == "backup_age")
                        assert backup_comp.status is ComponentHealthStatus.CRITICAL
                        assert "backup_age" in sweep.opened_keys
                        async with fac() as s:
                            alert = (
                                await s.execute(
                                    select(OpsAlert).where(
                                        OpsAlert.alert_key == "backup_age",
                                        OpsAlert.resolved_at.is_(None),
                                    )
                                )
                            ).scalar_one_or_none()
                            assert alert is not None
                            assert alert.severity == "critical"
                finally:
                    await eng.dispose()

            asyncio.run(_run_b3())
        finally:
            _drop_databases_force(b3_admin_url, created_dbs)


# ---------------------------------------------------------------------------
# B4：单租户 11 步可续跑恢复、三方对账防重放、第 6 步中断续跑、另一租户全程可用与旧库清理
# ---------------------------------------------------------------------------


def test_b4_single_tenant_11_step_restore_reconciliation_resume_and_bystander_availability(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """B4：单租户 11 步恢复演练（三方对账、防重放、单调计数、第 6 步崩溃续跑、旁观租户零中断与删旧库）。"""
    created_dbs: list[str] = []
    storage_root = tmp_path / "files"
    storage_root.mkdir()
    backup_root = tmp_path / "backups"
    backup_root.mkdir()

    with temporary_platform_database(platform_admin_url) as (_plat_db, platform_url):
        try:
            target, bystander = asyncio.run(
                _seed_plan_and_two_tenants(
                    platform_url,
                    platform_admin_url,
                    code_a="target",
                    code_b="bystander",
                    created_dbs=created_dbs,
                )
            )
            t0 = datetime(2026, 12, 6, 8, 0, 0, tzinfo=UTC)
            t_post = t0 + timedelta(minutes=30)

            kept_file_bytes = b"pre-restore-kept-content-123456"
            missing_file_bytes = b"pre-restore-deleted-on-disk"
            extra_file_bytes = b"post-restore-extra-disk-orphan"

            async def _prepare_t0_and_post_drift() -> dict[str, object]:
                eng = create_platform_engine(platform_url)
                fac = create_platform_session_factory(eng)
                pool = TenantEnginePool()
                try:
                    # 1. T0 数据：已有成员、两个已落盘文件、一条已发到平台队列的 T0 未转交发件箱行
                    pre_op_id = uuid4()
                    post_op_id = uuid4()
                    kept_file_id = uuid4()
                    missing_file_id = uuid4()

                    async with fac() as p_sess, p_sess.begin():
                        acc_exist = PlatformAccount(
                            username="target_exist",
                            display_name="存量员工",
                            email="exist@example.com",
                            password_hash=hash_password("Exist#2026!"),
                            status=PlatformAccountStatus.ACTIVE,
                            password_change_required=False,
                        )
                        acc_bystander = PlatformAccount(
                            username="bystander_user",
                            display_name="旁观租户成员",
                            email="bystander@example.com",
                            password_hash=hash_password("Bystander#2026!"),
                            status=PlatformAccountStatus.ACTIVE,
                            password_change_required=False,
                        )
                        p_sess.add_all([acc_exist, acc_bystander])
                        await p_sess.flush()

                        p_sess.add(
                            TenantMembership(
                                account_id=acc_exist.id,
                                tenant_id=target.id,
                                status=TenantMembershipStatus.ACTIVE,
                                created_at=t0 - timedelta(hours=1),
                            )
                        )
                        p_sess.add(
                            TenantMembership(
                                account_id=acc_bystander.id,
                                tenant_id=bystander.id,
                                status=TenantMembershipStatus.ACTIVE,
                                created_at=t0 - timedelta(hours=1),
                            )
                        )
                        # 平台侧登记 T0 之前已经转交执行完的 pre_op_id
                        p_sess.add(
                            TaskDispatch(
                                tenant_id=target.id,
                                business_op_id=pre_op_id,
                                task_name="exports.generate",
                                run_no=1,
                                kind="exports.generate",
                                title="恢复点前已完成的导出",
                                visibility=TaskVisibility.LISTED.value,
                                initiator_account_id=acc_exist.id,
                                status=TaskStatus.SUCCEEDED.value,
                                retryable=False,
                                created_at=t0 - timedelta(minutes=10),
                                finished_at=t0 - timedelta(minutes=5),
                            )
                        )

                    # 写 T0 租户库：Employee + 2 个 StoredFile + 1 条未标记 relayed_at 的发件箱（模拟备份瞬间未回写）
                    tenant_ns = StorageNamespace.tenant(target.id)
                    kept_key = build_storage_key(
                        tenant_ns,
                        category=FileCategory.EXPORT,
                        file_id=kept_file_id,
                        created_at=t0,
                    )
                    missing_key = build_storage_key(
                        tenant_ns,
                        category=FileCategory.EXPORT,
                        file_id=missing_file_id,
                        created_at=t0,
                    )
                    kept_path = resolve_storage_path(storage_root, tenant_ns, kept_key)
                    kept_path.parent.mkdir(parents=True, exist_ok=True)
                    kept_path.write_bytes(kept_file_bytes)
                    missing_path = resolve_storage_path(storage_root, tenant_ns, missing_key)
                    missing_path.parent.mkdir(parents=True, exist_ok=True)
                    missing_path.write_bytes(missing_file_bytes)

                    async with (
                        fac() as p_sess,
                        open_tenant_provisioning_session(
                            target.id, platform_session=p_sess, engine_pool=pool
                        ) as t_sess,
                        t_sess.begin(),
                    ):
                        root_dept = Department(name="总部", parent_id=None, sort_order=0)
                        t_sess.add(root_dept)
                        await t_sess.flush()

                        emp_exist = Employee(
                            account_id=acc_exist.id,
                            employee_type=EmployeeType.MEMBER.value,
                            employee_no="E001",
                            primary_department_id=root_dept.id,
                            display_name="存量员工",
                        )
                        t_sess.add(emp_exist)
                        await t_sess.flush()

                        t_sess.add_all(
                            [
                                StoredFile(
                                    id=kept_file_id,
                                    category=FileCategory.EXPORT.value,
                                    status=FileStatus.STAGED.value,
                                    owner_account_id=acc_exist.id,
                                    original_name="kept.csv",
                                    extension="csv",
                                    mime_type="text/csv",
                                    size_bytes=len(kept_file_bytes),
                                    sha256=hashlib.sha256(kept_file_bytes).hexdigest(),
                                    storage_key=kept_key,
                                    owner_employee_id=emp_exist.id,
                                    created_at=t0 - timedelta(minutes=20),
                                ),
                                StoredFile(
                                    id=missing_file_id,
                                    category=FileCategory.EXPORT.value,
                                    status=FileStatus.STAGED.value,
                                    owner_account_id=acc_exist.id,
                                    original_name="missing.csv",
                                    extension="csv",
                                    mime_type="text/csv",
                                    size_bytes=len(missing_file_bytes),
                                    sha256=hashlib.sha256(missing_file_bytes).hexdigest(),
                                    storage_key=missing_key,
                                    owner_employee_id=emp_exist.id,
                                    created_at=t0 - timedelta(minutes=15),
                                ),
                            ]
                        )
                        usage_row = await t_sess.get(TenantStorageUsage, 1)
                        if usage_row is None:
                            t_sess.add(
                                TenantStorageUsage(
                                    id=1,
                                    used_bytes=len(kept_file_bytes) + len(missing_file_bytes),
                                    file_count=2,
                                )
                            )
                        else:
                            usage_row.used_bytes = len(kept_file_bytes) + len(missing_file_bytes)
                            usage_row.file_count = 2
                        t_sess.add(
                            TenantOutbox(
                                business_op_id=pre_op_id,
                                run_no=1,
                                task_name="exports.generate",
                                payload={"tenant_id": str(target.id)},
                                created_at=t0 - timedelta(minutes=10),
                                relayed_at=None,
                            )
                        )

                    # 2. 在 T0 导出目标租户转储文件与清单
                    dump_file = backup_root / "dumps" / "20261206" / f"tenant_{target.code}.dump"
                    await asyncio.to_thread(
                        dump_database,
                        platform_url,
                        database_name=target.database_name,
                        output_path=dump_file,
                        tenant_id=target.id,
                        tenant_code=target.code,
                        snapshot_at=t0,
                    )

                    # 3. 制造 T0 后变化（新成员、新任务 todo、磁盘删改与孤立文件、策略与配置版本推进）
                    async with fac() as p_sess, p_sess.begin():
                        acc_post = PlatformAccount(
                            username="target_post_member",
                            display_name="恢复点后新增成员",
                            email="post@example.com",
                            password_hash=hash_password("Post#2026!"),
                            status=PlatformAccountStatus.ACTIVE,
                            password_change_required=False,
                        )
                        p_sess.add(acc_post)
                        await p_sess.flush()
                        p_sess.add(
                            TenantMembership(
                                account_id=acc_post.id,
                                tenant_id=target.id,
                                status=TenantMembershipStatus.ACTIVE,
                                created_at=t_post,
                            )
                        )
                        # 插入一条待执行的 procrastinate todo 作业 + 对应 task_dispatches（T0 后）
                        job_id = (
                            await p_sess.execute(
                                text(
                                    """
                                    INSERT INTO procrastinate_jobs (queue_name, task_name, args, status)
                                    VALUES ('default', 'exports.generate', CAST(:args AS jsonb), 'todo')
                                    RETURNING id
                                    """
                                ),
                                {"args": json.dumps({"tenant_id": str(target.id)})},
                            )
                        ).scalar_one()
                        p_sess.add(
                            TaskDispatch(
                                tenant_id=target.id,
                                business_op_id=post_op_id,
                                task_name="exports.generate",
                                procrastinate_job_id=int(job_id),
                                run_no=1,
                                kind="exports.generate",
                                title="恢复点后新建的导出任务",
                                visibility=TaskVisibility.LISTED.value,
                                initiator_account_id=acc_exist.id,
                                status=TaskStatus.QUEUED.value,
                                retryable=True,
                                created_at=t_post,
                            )
                        )

                    # 推进恢复前实时租户库的策略版本到 5、配置版本到 7
                    async with (
                        fac() as p_sess,
                        p_sess.begin(),
                        open_tenant_provisioning_session(
                            target.id, platform_session=p_sess, engine_pool=pool
                        ) as t_sess,
                        t_sess.begin(),
                    ):
                        await advance_policy_version_at_least(
                            t_sess,
                            platform_session=p_sess,
                            tenant_id=target.id,
                            min_previous_version=4,
                        )
                        await advance_tenant_config_version_at_least(
                            t_sess,
                            platform_session=p_sess,
                            tenant_id=target.id,
                            min_previous_version=6,
                        )

                    # 磁盘：删除 missing_path，新增恢复点后孤立文件
                    missing_path.unlink()
                    extra_key = build_storage_key(
                        tenant_ns,
                        category=FileCategory.STAGED_UPLOAD,
                        file_id=uuid4(),
                        created_at=t_post,
                    )
                    extra_path = resolve_storage_path(storage_root, tenant_ns, extra_key)
                    extra_path.parent.mkdir(parents=True, exist_ok=True)
                    extra_path.write_bytes(extra_file_bytes)

                    return {
                        "dump_file": dump_file,
                        "acc_post_id": acc_post.id,
                        "post_op_id": post_op_id,
                        "post_job_id": int(job_id),
                        "pre_op_id": pre_op_id,
                        "missing_file_id": missing_file_id,
                        "extra_path": extra_path,
                    }
                finally:
                    await pool.dispose_all()
                    await dispose_all_tenant_engines()
                    await eng.dispose()

            fixtures = asyncio.run(_prepare_t0_and_post_drift())
            dump_file = fixtures["dump_file"]
            assert isinstance(dump_file, Path)

            # 4. 并发在恢复期间持续查询 bystander 租户（证明另一租户全程零中断）
            bystander_url = build_tenant_database_url(platform_url, bystander.database_name)
            stop_probe = False
            bystander_ok_count = 0

            def _probe_bystander() -> int:
                nonlocal bystander_ok_count
                b_eng = create_engine(bystander_url, poolclass=NullPool)
                try:
                    while not stop_probe:
                        with b_eng.connect() as c:
                            assert c.execute(text("SELECT 1")).scalar_one() == 1
                            bystander_ok_count += 1
                    return bystander_ok_count
                finally:
                    b_eng.dispose()

            crashed_run_id: UUID | None = None

            def _crash_after_swap(step_name: str, rid: UUID) -> None:
                nonlocal crashed_run_id
                if step_name == "swap":
                    crashed_run_id = rid
                    raise RuntimeError("simulated worker/cli crash right after step 6 swap")

            # 第 1 次执行：在第 6 步 swap 完成后模拟崩溃，目标租户必须停留在 MAINTENANCE
            with ThreadPoolExecutor(max_workers=1) as executor:
                probe_future = executor.submit(_probe_bystander)
                try:
                    with pytest.raises(TenantRestoreError):
                        asyncio.run(
                            run_tenant_restore(
                                platform_database_url=platform_url,
                                migration_database_url=platform_url,
                                file_storage_root=storage_root,
                                tenant_code=target.code,
                                dump_path=dump_file,
                                on_step_completed=_crash_after_swap,
                            )
                        )
                    assert crashed_run_id is not None

                    # 崩溃后核对状态：run=failed，target=MAINTENANCE
                    async def _assert_crashed_state() -> None:
                        eng = create_platform_engine(platform_url)
                        fac = create_platform_session_factory(eng)
                        try:
                            async with fac() as s:
                                run_row = await s.get(TenantRestoreRun, crashed_run_id)
                                assert run_row is not None
                                assert run_row.status == TenantRestoreStatus.FAILED.value
                                assert "swap" in run_row.step_timestamps
                                t_row = await s.get(Tenant, target.id)
                                assert t_row is not None
                                assert t_row.lifecycle_status == TenantLifecycleStatus.MAINTENANCE
                        finally:
                            await eng.dispose()

                    asyncio.run(_assert_crashed_state())

                    # 第 2 次执行：使用 --resume 从第 7 步无缝续跑至全部 11 步完成
                    res = asyncio.run(
                        run_tenant_restore(
                            platform_database_url=platform_url,
                            migration_database_url=platform_url,
                            file_storage_root=storage_root,
                            resume_run_id=crashed_run_id,
                        )
                    )
                finally:
                    stop_probe = True
                    assert probe_future.result() > 0

            assert res.status == TenantRestoreStatus.COMPLETED
            assert res.total_duration_seconds < 1800  # 远低于 30 分钟 RTO
            assert set(res.step_timings.keys()) == set(RESTORE_STEPS)
            assert res.preserved_database_name is not None
            created_dbs.append(res.preserved_database_name)

            # 5. 全面验证三方对账、单调计数前推、旧任务不可重试与发件箱零重放
            async def _verify_post_restore_invariants() -> None:
                eng = create_platform_engine(platform_url)
                fac = create_platform_session_factory(eng)
                pool = TenantEnginePool()
                try:
                    async with fac() as p_sess:
                        # 租户回到 READY
                        t_row = await p_sess.get(Tenant, target.id)
                        assert t_row is not None
                        assert t_row.lifecycle_status == TenantLifecycleStatus.READY

                        # 成员对账：恢复点后新增成员已停用且进入对账报告
                        mem_post = await p_sess.get(
                            TenantMembership,
                            {"account_id": fixtures["acc_post_id"], "tenant_id": target.id},
                        )
                        assert mem_post is not None
                        assert mem_post.status == TenantMembershipStatus.DISABLED
                        members_report = res.reconcile_report["members"]
                        assert isinstance(members_report, dict)
                        assert members_report["deactivated_count"] == 1

                        # 队列对账：恢复点后任务已作废且 retryable=False、todo 作业已取消、零新增作业
                        post_dispatch = (
                            await p_sess.execute(
                                select(TaskDispatch).where(TaskDispatch.business_op_id == fixtures["post_op_id"])
                            )
                        ).scalar_one()
                        assert post_dispatch.status == TaskStatus.FAILED.value
                        assert post_dispatch.retryable is False
                        assert post_dispatch.voided_by_restore_run_id == res.run_id
                        assert "已作废" in (post_dispatch.error_message or "")

                        job_status = (
                            await p_sess.execute(
                                text("SELECT status::text FROM procrastinate_jobs WHERE id = :jid"),
                                {"jid": fixtures["post_job_id"]},
                            )
                        ).scalar_one()
                        assert job_status == "cancelled"
                        # 平台队列总作业数维持为 1（零重放）
                        total_jobs = (
                            await p_sess.execute(text("SELECT COUNT(*)::int FROM procrastinate_jobs"))
                        ).scalar_one()
                        assert total_jobs == 1

                        # 验证手动重试已作废任务必须抛出 TASK_NOT_RETRYABLE（409）
                        post_op_uuid = fixtures["post_op_id"]
                        assert isinstance(post_op_uuid, UUID)
                        with pytest.raises(AppError) as exc_info:
                            await prepare_tenant_task_retry(
                                p_sess,
                                tenant_id=target.id,
                                business_op_id=post_op_uuid,
                            )
                        assert exc_info.value.code is ErrorCode.TASK_NOT_RETRYABLE

                        # 审计记录包含 tenant.restore_started 与 tenant.restore_completed
                        audit_actions = set(
                            (
                                await p_sess.execute(
                                    select(PlatformAuditLog.action).where(
                                        PlatformAuditLog.action.in_(
                                            (
                                                AuditAction.TENANT_RESTORE_STARTED.value,
                                                AuditAction.TENANT_RESTORE_COMPLETED.value,
                                            )
                                        )
                                    )
                                )
                            )
                            .scalars()
                            .all()
                        )
                        assert AuditAction.TENANT_RESTORE_STARTED.value in audit_actions
                        assert AuditAction.TENANT_RESTORE_COMPLETED.value in audit_actions

                    # 校验租户库侧：发件箱已标记已转交、缺失文件置 purged、用量重算准确、单调计数严格前推
                    async with (
                        fac() as p_sess,
                        open_tenant_provisioning_session(
                            target.id, platform_session=p_sess, engine_pool=pool
                        ) as t_sess,
                    ):
                        ob = (
                            await t_sess.execute(
                                select(TenantOutbox).where(TenantOutbox.business_op_id == fixtures["pre_op_id"])
                            )
                        ).scalar_one()
                        assert ob.relayed_at is not None, "恢复点前已发平台队列的发件箱记录必须标记已转交防止重放"

                        missing_sf = await t_sess.get(StoredFile, fixtures["missing_file_id"])
                        assert missing_sf is not None
                        assert missing_sf.status == FileStatus.PURGED.value

                        usage = await t_sess.get(TenantStorageUsage, 1)
                        assert usage is not None
                        assert usage.used_bytes == len(kept_file_bytes)
                        assert usage.file_count == 1

                        new_pol = await read_policy_version(t_sess)
                        new_cfg = await read_tenant_config_version(t_sess)
                        assert new_pol >= 6, f"权限策略版本必须严格大于 max(5, 1)，实际 {new_pol}"
                        assert new_cfg >= 8, f"租户配置版本必须严格大于 max(7, 1)，实际 {new_cfg}"

                    # 磁盘上多出的孤立文件已被移入 pending_cleanup/
                    extra_path = fixtures["extra_path"]
                    assert isinstance(extra_path, Path)
                    assert not extra_path.exists()
                    pending_dir = storage_root / "pending_cleanup" / "tenants" / str(target.id)
                    assert any(p.is_file() for p in pending_dir.rglob("*"))
                finally:
                    await pool.dispose_all()
                    await dispose_all_tenant_engines()
                    await eng.dispose()

            asyncio.run(_verify_post_restore_invariants())

            # 6. HTTP 验证我的任务中心展示该已作废任务为 failed、retryable=False、无重试入口
            app_settings = Settings(
                app_env=AppEnv.TEST,
                platform_database_url=SecretStr(platform_url),
                migration_database_url=SecretStr(platform_url),
                token_signing_key=SecretStr(secrets.token_hex(32)),
                config_encryption_key=SecretStr(TEST_CONFIG_ENCRYPTION_KEY),
                file_storage_root=storage_root,
                file_delivery_mode=FileDeliveryMode.DIRECT,
                backup_root=backup_root,
            )
            with TestClient(create_app(settings=app_settings)) as client:
                login_r = client.post(
                    "/api/v1/session/login",
                    json={"login": "target_exist", "password": "Exist#2026!"},
                )
                assert login_r.status_code == 200, login_r.text
                enter_r = client.post(
                    "/api/v1/session/tenant",
                    headers={
                        "Authorization": f"Bearer {login_r.json()['access_token']}",
                        "X-Requested-With": "XMLHttpRequest",
                    },
                    json={"tenant_id": str(target.id)},
                )
                assert enter_r.status_code == 200, enter_r.text
                t_token = enter_r.json()["access_token"]

                tasks_r = client.get(
                    "/api/v1/me/tasks",
                    headers={"Authorization": f"Bearer {t_token}"},
                )
                assert tasks_r.status_code == 200, tasks_r.text
                voided_item = next(
                    item for item in tasks_r.json()["items"] if item["task_id"] == str(fixtures["post_op_id"])
                )
                assert voided_item["status"] == "failed"
                assert voided_item["retryable"] is False
                assert voided_item["retry_operation"] is None
                assert "已作废" in (voided_item["error_message"] or "")

            # 7. restore-cleanup 校验库身份标记后删除保留旧库并记审计
            cleanup_res = asyncio.run(
                run_tenant_restore_cleanup(
                    platform_database_url=platform_url,
                    migration_database_url=platform_url,
                    run_id=res.run_id,
                )
            )
            assert cleanup_res.dropped is True
            created_dbs.remove(cleanup_res.preserved_database_name)

            # 确认旧库确实已不存在且 tenant.restore_cleanup 审计已写入
            check_eng = create_engine(platform_admin_url, poolclass=NullPool)
            try:
                with check_eng.connect() as c:
                    exists = c.execute(
                        text("SELECT 1 FROM pg_database WHERE datname = :db"),
                        {"db": cleanup_res.preserved_database_name},
                    ).scalar_one_or_none()
                    assert exists is None
            finally:
                check_eng.dispose()
        finally:
            _drop_databases_force(platform_admin_url, created_dbs)


def test_upgrade_records_tenant_contention_and_unknown_writeback(
    platform_admin_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同次维护窗口中，另一迁移占锁与终态未确认都不能报告为已经隔离的租户失败。"""
    import psycopg.errors as pg_errors
    from sqlalchemy.ext.asyncio import AsyncSession

    import app.tenancy.migrator as migrator

    created_dbs: list[str] = []
    with temporary_platform_database(platform_admin_url, use_template=False) as (_, platform_url):
        eng = create_engine(platform_url, poolclass=NullPool)
        try:
            first, second = asyncio.run(
                _seed_plan_and_two_tenants(
                    platform_url,
                    platform_admin_url,
                    code_a="a_busy",
                    code_b="b_late",
                    created_dbs=created_dbs,
                )
            )
            lock = migrator._lock_tenant_row
            calls = 0

            async def fail_second_writeback(session: AsyncSession, tenant_id: UUID) -> Tenant:
                nonlocal calls
                if tenant_id == second.id:
                    calls += 1
                    if calls == 2:
                        raise pg_errors.LockNotAvailable("模拟平台终态回写超时")
                return await lock(session, tenant_id)

            async def upgrade() -> MaintenanceUpgradeResult:
                try:
                    return await run_maintenance_upgrade(
                        platform_database_url=platform_url,
                        migration_database_url=platform_url,
                        backup_root=tmp_path,
                        release_tag="v1.1.0",
                    )
                finally:
                    await dispose_all_tenant_engines()

            with eng.connect() as conn, monkeypatch.context() as patch:
                conn.execute(text("SELECT pg_advisory_lock(:k)"), {"k": migrator.tenant_migration_lock_key(first.id)})
                patch.setattr(migrator, "_lock_tenant_row", fail_second_writeback)
                result = asyncio.run(upgrade())
                states = conn.execute(
                    text("SELECT code, lifecycle_status, migration_status FROM tenants ORDER BY code")
                ).all()
                assert states == [(first.code, "ready", "completed"), (second.code, "ready", "migrating")]
                assert result.failed_tenant_codes == (second.code, first.code)
                assert result.unconfirmed_tenant_codes == (second.code, first.code)
                assert result.exit_code == EXIT_POST_MIGRATE_ERROR
                run = json.loads((result.run_dir / "run.json").read_text(encoding="utf-8"))
                step = run["steps"]["migrate_tenants"]
                assert step["status"] == "unconfirmed"
                assert step["unconfirmed_tenant_codes"] == [second.code, first.code]
                assert step["tenant_issues"] == [
                    {
                        "tenant_code": first.code,
                        "outcome": "in_progress",
                        "status_persisted": False,
                        "migration_status": "completed",
                        "lifecycle_status": "ready",
                    },
                    {
                        "tenant_code": second.code,
                        "outcome": "failed",
                        "status_persisted": None,
                        "migration_status": "migrating",
                        "lifecycle_status": "ready",
                    },
                ]
        finally:
            eng.dispose()
            _drop_databases_force(platform_admin_url, created_dbs)
