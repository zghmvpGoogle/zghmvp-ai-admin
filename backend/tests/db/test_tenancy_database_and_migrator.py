"""真实 PostgreSQL 18 建库/删库原语、逐库迁移执行器、并发迁移锁与服务器命令端到端测试。"""

import asyncio
import io
import json
import logging
import os
import pwd
import secrets
import shutil
import subprocess
import sys
import threading
from collections.abc import Callable, Coroutine
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi import Header
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession
from sqlalchemy.pool import NullPool

from app.auth.authorization import TenantGrants
from app.auth.guard import TenantContext, get_tenant_context
from app.auth.permission_engine import (
    AuthorizationInput,
    evaluate_effective_grants,
)
from app.auth.permission_engine import (
    DepartmentClosure as EngineDepartmentClosure,
)
from app.cli import main as cli_main
from app.core.cancellation import await_completion
from app.core.deps import TenantReadSession
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import generate_encryption_key
from app.core.settings import AppEnv, Settings
from app.db.platform.accounts import PlatformAccount
from app.db.platform.audit import AuditAction, AuditActorType, PlatformAuditLog
from app.db.platform.plans import Plan
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.platform.tenants import Tenant, TenantLifecycleStatus, TenantMigrationStatus
from app.main import create_app
from app.tenancy import (
    CreateTenantDatabaseOutcome,
    DropTenantDatabaseOutcome,
    TenantDatabaseConflictError,
    TenantEnginePool,
    TenantMigrationOutcome,
    TenantMigrationResult,
    create_tenant_database,
    dispose_all_tenant_engines,
    drop_tenant_database,
    get_platform_schema_head,
    get_tenant_schema_head,
    migrate_all_tenants,
    migrate_tenant,
    open_tenant_session,
    tenant_database_lock_key,
    tenant_database_name,
    tenant_identity_marker,
    tenant_migration_lock_key,
)
from app.tenancy.database import format_safe_database_error
from tests.conftest import ALEMBIC_INI, BACKEND_DIR, TEST_STORAGE_ROOT, temporary_platform_database
from tests.support.pg import async_wait_for_lock_waiters, drop_database_force, wait_for_lock_waiters

_REAL_TENANT_MIGRATIONS_DIR = BACKEND_DIR / "migrations" / "tenant"
_EXTRA_REVISION_ID = "9900aabbcc01"
_LOCK_TEST_REVISION_ID = "9900aabbcc02"

# 并发迁移锁 / 并发 Alembic / 取消 / 行锁测试使用的跨线程同步对象
_CONCURRENT_MIGRATION_ENTERED: threading.Event | None = None
_CONCURRENT_MIGRATION_RELEASE: threading.Event | None = None
_SERIAL_TRACE_LOCK = threading.Lock()
_SERIAL_TRACE: list[tuple[str, str, int, int]] = []
_CANCEL_ENTERED: threading.Event | None = None
_CANCEL_RELEASE: threading.Event | None = None
_ROW_LOCK_ENTERED: threading.Event | None = None
_ROW_LOCK_RELEASE: threading.Event | None = None


def _run_async[T](coro: Coroutine[object, object, T]) -> T:
    return asyncio.run(coro)


def _real_os_user() -> str:
    return pwd.getpwuid(os.getuid()).pw_name


def _random_code(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex[:8]}"


def _make_settings(platform_db_url: str) -> Settings:
    return Settings(
        platform_database_url=SecretStr(platform_db_url),
        migration_database_url=SecretStr(platform_db_url),
        token_signing_key=SecretStr(secrets.token_hex(32)),
        config_encryption_key=SecretStr(generate_encryption_key()),
        app_env=AppEnv.TEST,
        file_storage_root=TEST_STORAGE_ROOT,
    )


def _assert_databases_absent(admin_url: str, db_names: list[str]) -> None:
    if not db_names:
        return
    engine = create_engine(admin_url, poolclass=NullPool)
    try:
        with engine.connect() as conn:
            found = [
                str(row[0])
                for row in conn.execute(
                    text("SELECT datname FROM pg_database WHERE datname = ANY(:names)"),
                    {"names": db_names},
                ).all()
            ]
            assert found == [], f"测试结束后残留临时数据库：{found}"
    finally:
        engine.dispose()


def _force_drop_database_if_exists(admin_url: str, db_name: str) -> None:
    drop_database_force(admin_url, db_name)


def _build_test_alembic_config_with_extra_revision(
    tmp_path: Path,
    *,
    revision_id: str,
    upgrade_body: str,
    downgrade_body: str = "    pass",
) -> tuple[Config, str]:
    """在临时目录拷贝真实 migrations/tenant 并追加一条仅测试用的迁移修订，返回显式 Config 与新 head。"""
    base_head = get_tenant_schema_head()
    work_dir = tmp_path / f"tenant_migrations_{revision_id}_{uuid4().hex[:6]}"
    shutil.copytree(_REAL_TENANT_MIGRATIONS_DIR, work_dir)

    extra_file = work_dir / "versions" / f"20261204_{revision_id}_test_extra.py"
    extra_file.write_text(
        f'''"""仅测试用额外修订：{revision_id}"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "{revision_id}"
down_revision: str | Sequence[str] | None = "{base_head}"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
{upgrade_body}


def downgrade() -> None:
{downgrade_body}
''',
        encoding="utf-8",
    )

    cfg = Config()
    cfg.set_main_option("script_location", str(work_dir))
    cfg.set_main_option("prepend_sys_path", str(BACKEND_DIR))
    cfg.set_main_option("path_separator", "os")
    heads = ScriptDirectory.from_config(cfg).get_heads()
    assert heads == [revision_id]
    return cfg, revision_id


async def _seed_tenant(
    session: AsyncSession,
    *,
    tenant_id: UUID | None = None,
    code: str,
    lifecycle_status: TenantLifecycleStatus = TenantLifecycleStatus.PROVISIONING,
    schema_revision: str | None = None,
    migration_status: TenantMigrationStatus = TenantMigrationStatus.PENDING,
) -> Tenant:
    suffix = uuid4().hex[:8]
    initiator = PlatformAccount(
        username=f"mig_init_{suffix}",
        display_name=f"发起人_{suffix}",
        email=f"mig_init_{suffix}@example.com",
        password_hash="$argon2id$v=19$m=65536,t=3,p=4$dummy$hash",
    )
    plan = Plan(code=f"plan_{suffix}", name=f"套餐_{suffix}")
    session.add_all([initiator, plan])
    await session.flush()

    tenant = Tenant(
        id=tenant_id if tenant_id is not None else uuid4(),
        code=code,
        name=f"租户_{code}",
        plan_id=plan.id,
        lifecycle_status=lifecycle_status,
        database_name=tenant_database_name(code),
        schema_revision=schema_revision,
        migration_status=migration_status,
        initiated_by_account_id=initiator.id,
    )
    session.add(tenant)
    await session.commit()
    await session.refresh(tenant)
    return tenant


def _collect_forbidden_url_fragments(db_url: str) -> list[str]:
    parsed = make_url(db_url)
    fragments = ["postgresql://", "postgresql+psycopg://", db_url]
    if parsed.password:
        fragments.append(parsed.password)
    return [item for item in fragments if item]


def _assert_no_secrets_in_text(content: str, forbidden_fragments: list[str]) -> None:
    for fragment in forbidden_fragments:
        assert fragment not in content, f"输出或记录意外包含敏感连接信息：{fragment!r}"


def test_hard_acceptance_dual_tenant_fault_isolation_and_single_tenant_resume(
    platform_admin_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """【硬验收】双租户故障隔离：A 升级可用、B 冲突进维护中返回 TENANT_MAINTENANCE，修复后单租户续跑恢复已就绪。"""
    base_head = get_tenant_schema_head()
    code_a = _random_code("a_ok")
    code_b = _random_code("b_fail")
    id_a = uuid4()
    id_b = uuid4()
    db_a = tenant_database_name(code_a)
    db_b = tenant_database_name(code_b)

    extra_cfg, extra_head = _build_test_alembic_config_with_extra_revision(
        tmp_path,
        revision_id=_EXTRA_REVISION_ID,
        upgrade_body=(
            "    op.create_table(\n"
            '        "test_s2_t5_items",\n'
            '        sa.Column("id", sa.Integer(), primary_key=True),\n'
            '        sa.Column("label", sa.String(64), nullable=False),\n'
            "    )"
        ),
        downgrade_body='    op.drop_table("test_s2_t5_items")',
    )

    with temporary_platform_database(platform_admin_url) as (_platform_db, platform_db_url):
        forbidden = _collect_forbidden_url_fragments(platform_db_url)
        settings = _make_settings(platform_db_url)
        expected_os_user = _real_os_user()

        try:
            # 1. 使用原语创建并迁移两个已就绪租户 A、B 到当前仓库真实 head
            async def _setup_ready_tenants() -> None:
                platform_engine = create_platform_engine(platform_db_url)
                factory = create_platform_session_factory(platform_engine)
                try:
                    res_a = await create_tenant_database(platform_db_url, tenant_id=id_a, tenant_code=code_a)
                    res_b = await create_tenant_database(platform_db_url, tenant_id=id_b, tenant_code=code_b)
                    assert res_a.outcome is CreateTenantDatabaseOutcome.CREATED
                    assert res_b.outcome is CreateTenantDatabaseOutcome.CREATED

                    async with factory() as sess:
                        await _seed_tenant(
                            sess, tenant_id=id_a, code=code_a, lifecycle_status=TenantLifecycleStatus.READY
                        )
                        await _seed_tenant(
                            sess, tenant_id=id_b, code=code_b, lifecycle_status=TenantLifecycleStatus.READY
                        )

                    mig_a = await migrate_tenant(id_a, platform_engine=platform_engine)
                    mig_b = await migrate_tenant(id_b, platform_engine=platform_engine)
                    assert mig_a.outcome is TenantMigrationOutcome.SUCCEEDED
                    assert mig_a.schema_revision == base_head
                    assert mig_b.outcome is TenantMigrationOutcome.SUCCEEDED
                    assert mig_b.schema_revision == base_head
                finally:
                    await dispose_all_tenant_engines()
                    await platform_engine.dispose()

            _run_async(_setup_ready_tenants())

            # 2. 在租户 B 库预置同名冲突表，制造真实迁移失败
            b_engine = create_engine(make_url(platform_db_url).set(database=db_b), poolclass=NullPool)
            try:
                with b_engine.begin() as conn:
                    conn.execute(text("CREATE TABLE test_s2_t5_items (id INT PRIMARY KEY)"))
            finally:
                b_engine.dispose()

            # 3. 通过 app.cli 执行全量迁移 tenants migrate（使用含测试额外修订的显式 Alembic Config）
            out_batch, err_batch = io.StringIO(), io.StringIO()
            exit_code_batch = cli_main(
                ["tenants", "migrate"],
                settings=settings,
                alembic_config=extra_cfg,
                stdout=out_batch,
                stderr=err_batch,
            )
            batch_stdout = out_batch.getvalue()
            batch_stderr = err_batch.getvalue()

            assert exit_code_batch != 0
            assert batch_stderr == ""
            assert code_a in batch_stdout
            assert code_b in batch_stdout
            assert "成功：1" in batch_stdout
            assert "失败：1" in batch_stdout
            _assert_no_secrets_in_text(batch_stdout, forbidden)

            # 模拟新版本应用已上线：代码期望租户库版本为 extra_head
            monkeypatch.setattr("app.tenancy.routing.get_tenant_schema_head", lambda: extra_head)

            # 4. 校验平台库状态、open_tenant_session(A) 可读写、open_tenant_session(B) 与探针路由返回 TENANT_MAINTENANCE
            async def _verify_after_batch_failure() -> None:
                platform_engine = create_platform_engine(platform_db_url)
                factory = create_platform_session_factory(platform_engine)
                try:
                    async with factory() as p_sess:
                        t_a = await p_sess.get(Tenant, id_a)
                        t_b = await p_sess.get(Tenant, id_b)
                        assert t_a is not None
                        assert t_b is not None

                        assert t_a.schema_revision == extra_head
                        assert t_a.migration_status is TenantMigrationStatus.COMPLETED
                        assert t_a.migration_error is None
                        assert t_a.lifecycle_status is TenantLifecycleStatus.READY

                        assert t_b.schema_revision == base_head
                        assert t_b.migration_status is TenantMigrationStatus.FAILED
                        assert t_b.lifecycle_status is TenantLifecycleStatus.MAINTENANCE
                        assert t_b.migration_error is not None
                        assert "DuplicateTable" in t_b.migration_error
                        _assert_no_secrets_in_text(t_b.migration_error, forbidden)

                        # A 可正常读写新迁移出来的表
                        async with open_tenant_session(id_a, platform_session=p_sess) as sess_a:
                            await sess_a.execute(
                                text("INSERT INTO test_s2_t5_items (id, label) VALUES (1, 'tenant_a_ok')")
                            )
                            await sess_a.commit()
                            label = (
                                await sess_a.execute(text("SELECT label FROM test_s2_t5_items WHERE id = 1"))
                            ).scalar_one()
                            assert label == "tenant_a_ok"

                        # B 直接拒绝并返回 TENANT_MAINTENANCE
                        with pytest.raises(AppError) as b_exc:
                            async with open_tenant_session(id_b, platform_session=p_sess):
                                pass
                        assert b_exc.value.code is ErrorCode.TENANT_MAINTENANCE
                        assert b_exc.value.status_code == 503
                finally:
                    await dispose_all_tenant_engines()
                    await platform_engine.dispose()

            _run_async(_verify_after_batch_failure())

            # FastAPI 探针路由核对：A 正常 200，B 返回 503 TENANT_MAINTENANCE
            app = create_app(settings=settings)

            def _tenant_context_from_header(x_test_tenant_id: str = Header()) -> TenantContext:
                probe_emp_id = uuid4()
                empty_raw = evaluate_effective_grants(
                    AuthorizationInput(
                        employee_id=probe_emp_id,
                        departments=EngineDepartmentClosure.from_pairs((), ()),
                        roles=(),
                        assignments=(),
                        deny_rules=(),
                        plan_permissions=frozenset(),
                    )
                )
                return TenantContext(
                    tenant_id=UUID(x_test_tenant_id),
                    tenant_code="probe",
                    tenant_name="Probe",
                    account_id=uuid4(),
                    employee_id=probe_emp_id,
                    session_id=uuid4(),
                    session_version=1,
                    plan_permissions=frozenset(),
                    request_id="probe",
                    grants=TenantGrants(raw=empty_raw, plan_permissions=frozenset(), policy_version=1),
                )

            app.dependency_overrides[get_tenant_context] = _tenant_context_from_header

            @app.get("/_probe/tenant-items")
            async def _probe_items(tenant_session: TenantReadSession) -> dict[str, object]:
                db_name = (await tenant_session.execute(text("SELECT current_database()"))).scalar_one()
                count = (await tenant_session.execute(text("SELECT COUNT(*) FROM test_s2_t5_items"))).scalar_one()
                return {"database": db_name, "count": int(count)}

            with TestClient(app) as client:
                resp_a = client.get("/_probe/tenant-items", headers={"X-Test-Tenant-Id": str(id_a)})
                assert resp_a.status_code == 200
                assert resp_a.json() == {"database": db_a, "count": 1}

                resp_b = client.get("/_probe/tenant-items", headers={"X-Test-Tenant-Id": str(id_b)})
                assert resp_b.status_code == 503
                assert resp_b.json()["code"] == ErrorCode.TENANT_MAINTENANCE.value

            # 5. 删除 B 库冲突对象后，调用 app.cli 单租户续跑 tenants migrate --tenant <B>
            b_fix_engine = create_engine(make_url(platform_db_url).set(database=db_b), poolclass=NullPool)
            try:
                with b_fix_engine.begin() as conn:
                    conn.execute(text("DROP TABLE test_s2_t5_items"))
            finally:
                b_fix_engine.dispose()

            out_resume, err_resume = io.StringIO(), io.StringIO()
            exit_code_resume = cli_main(
                ["tenants", "migrate", "--tenant", code_b],
                settings=settings,
                alembic_config=extra_cfg,
                stdout=out_resume,
                stderr=err_resume,
            )
            resume_stdout = out_resume.getvalue()
            assert exit_code_resume == 0
            assert err_resume.getvalue() == ""
            assert code_b in resume_stdout
            assert "已从维护中恢复为已就绪" in resume_stdout
            _assert_no_secrets_in_text(resume_stdout, forbidden)

            # 6. 校验 B 恢复已就绪、可读写，且平台审计包含各一条失败与恢复记录（无任何连接串/口令）
            async def _verify_after_resume_and_audit() -> None:
                platform_engine = create_platform_engine(platform_db_url)
                factory = create_platform_session_factory(platform_engine)
                try:
                    async with factory() as p_sess:
                        t_b = await p_sess.get(Tenant, id_b)
                        assert t_b is not None
                        assert t_b.schema_revision == extra_head
                        assert t_b.migration_status is TenantMigrationStatus.COMPLETED
                        assert t_b.migration_error is None
                        assert t_b.lifecycle_status is TenantLifecycleStatus.READY

                        async with open_tenant_session(id_b, platform_session=p_sess) as sess_b:
                            await sess_b.execute(
                                text("INSERT INTO test_s2_t5_items (id, label) VALUES (2, 'tenant_b_recovered')")
                            )
                            await sess_b.commit()
                            label = (
                                await sess_b.execute(text("SELECT label FROM test_s2_t5_items WHERE id = 2"))
                            ).scalar_one()
                            assert label == "tenant_b_recovered"

                        all_audits = (
                            (await p_sess.execute(select(PlatformAuditLog).order_by(PlatformAuditLog.occurred_at)))
                            .scalars()
                            .all()
                        )
                        failed_audits = [
                            row for row in all_audits if row.action == AuditAction.TENANT_MIGRATION_FAILED.value
                        ]
                        recovered_audits = [
                            row for row in all_audits if row.action == AuditAction.TENANT_MIGRATION_RECOVERED.value
                        ]
                        assert len(failed_audits) == 1
                        assert len(recovered_audits) == 1

                        for audit_row in (failed_audits[0], recovered_audits[0]):
                            assert audit_row.actor_type is AuditActorType.CLI
                            assert audit_row.actor_account_id is None
                            assert audit_row.actor_description == f"os_user={expected_os_user}"
                            assert audit_row.target_type == "tenant"
                            assert audit_row.target_id == str(id_b)
                            assert audit_row.detail["tenant_code"] == code_b
                            assert audit_row.detail["os_user"] == expected_os_user

                        # 全审计表明文扫描：严禁包含连接串或口令
                        for row in all_audits:
                            serialized = json.dumps(
                                {
                                    "actor_description": row.actor_description,
                                    "action": row.action,
                                    "target_type": row.target_type,
                                    "target_id": row.target_id,
                                    "reason": row.reason,
                                    "detail": row.detail,
                                },
                                ensure_ascii=False,
                            )
                            _assert_no_secrets_in_text(serialized, forbidden)
                finally:
                    await dispose_all_tenant_engines()
                    await platform_engine.dispose()

            _run_async(_verify_after_resume_and_audit())

            with TestClient(app) as client:
                resp_b_ok = client.get("/_probe/tenant-items", headers={"X-Test-Tenant-Id": str(id_b)})
                assert resp_b_ok.status_code == 200
                assert resp_b_ok.json() == {"database": db_b, "count": 1}
        finally:

            async def _cleanup() -> None:
                await dispose_all_tenant_engines()
                await drop_tenant_database(platform_db_url, tenant_id=id_a, tenant_code=code_a)
                await drop_tenant_database(platform_db_url, tenant_id=id_b, tenant_code=code_b)

            _run_async(_cleanup())

    _assert_databases_absent(platform_admin_url, [db_a, db_b])


def test_concurrent_migration_advisory_lock_blocks_second_runner_and_releases_cleanly(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """两个并发连接同时迁移同一租户时只有一个执行，另一个报“迁移进行中”且不损坏状态、不残留锁。"""
    global _CONCURRENT_MIGRATION_ENTERED, _CONCURRENT_MIGRATION_RELEASE

    code = _random_code("lock_t")
    tenant_id = uuid4()
    db_name = tenant_database_name(code)
    lock_key = tenant_migration_lock_key(tenant_id)

    entered = threading.Event()
    release = threading.Event()
    _CONCURRENT_MIGRATION_ENTERED = entered
    _CONCURRENT_MIGRATION_RELEASE = release

    lock_cfg, lock_head = _build_test_alembic_config_with_extra_revision(
        tmp_path,
        revision_id=_LOCK_TEST_REVISION_ID,
        upgrade_body=(
            "    import tests.db.test_tenancy_database_and_migrator as mod\n"
            "    assert mod._CONCURRENT_MIGRATION_ENTERED is not None\n"
            "    assert mod._CONCURRENT_MIGRATION_RELEASE is not None\n"
            "    mod._CONCURRENT_MIGRATION_ENTERED.set()\n"
            "    assert mod._CONCURRENT_MIGRATION_RELEASE.wait(timeout=15), '等待释放并发迁移锁测试信号超时'\n"
            '    op.create_table("test_lock_ok", sa.Column("id", sa.Integer(), primary_key=True))'
        ),
        downgrade_body='    op.drop_table("test_lock_ok")',
    )

    with temporary_platform_database(platform_admin_url) as (_platform_db, platform_db_url):
        try:

            async def _scenario() -> None:
                platform_engine = create_platform_engine(platform_db_url)
                factory = create_platform_session_factory(platform_engine)
                try:
                    await create_tenant_database(platform_db_url, tenant_id=tenant_id, tenant_code=code)
                    async with factory() as sess:
                        await _seed_tenant(
                            sess,
                            tenant_id=tenant_id,
                            code=code,
                            lifecycle_status=TenantLifecycleStatus.READY,
                        )
                    init_res = await migrate_tenant(tenant_id, platform_engine=platform_engine)
                    assert init_res.outcome is TenantMigrationOutcome.SUCCEEDED

                    # 启动第一个迁移协程，并在迁移中途暂停
                    task_1 = asyncio.create_task(
                        migrate_tenant(tenant_id, platform_engine=platform_engine, alembic_config=lock_cfg)
                    )
                    assert await asyncio.to_thread(entered.wait, 15.0)

                    # 确认此时平台库可见 migrating 状态，且 pg_locks 中持有该租户咨询锁
                    async with factory() as sess:
                        mid = await sess.get(Tenant, tenant_id, populate_existing=True)
                        assert mid is not None
                        assert mid.migration_status is TenantMigrationStatus.MIGRATING
                        lock_count = (
                            await sess.execute(
                                text(
                                    "SELECT COUNT(*) FROM pg_locks "
                                    "WHERE locktype = 'advisory' AND objsubid = 1 "
                                    "AND ((classid::bigint << 32) | (objid::bigint & x'ffffffff'::bigint)) = :key"
                                ),
                                {"key": lock_key},
                            )
                        ).scalar_one()
                        assert lock_count == 1

                    # 启动第二个并发迁移：立即返回“迁移进行中”，且绝不覆写状态
                    res_2 = await migrate_tenant(tenant_id, platform_engine=platform_engine, alembic_config=lock_cfg)
                    assert res_2.outcome is TenantMigrationOutcome.IN_PROGRESS
                    assert res_2.error_message == "迁移进行中"

                    async with factory() as sess:
                        still_mid = await sess.get(Tenant, tenant_id, populate_existing=True)
                        assert still_mid is not None
                        assert still_mid.migration_status is TenantMigrationStatus.MIGRATING
                        assert still_mid.lifecycle_status is TenantLifecycleStatus.READY

                    # 放行第一个迁移协程并验证最终状态与锁彻底释放
                    release.set()
                    res_1 = await task_1
                    assert res_1.outcome is TenantMigrationOutcome.SUCCEEDED
                    assert res_1.schema_revision == lock_head
                    assert res_1.lifecycle_status is TenantLifecycleStatus.READY

                    async with factory() as sess:
                        after = await sess.get(Tenant, tenant_id, populate_existing=True)
                        assert after is not None
                        assert after.schema_revision == lock_head
                        assert after.migration_status is TenantMigrationStatus.COMPLETED
                        assert after.migration_error is None
                        remaining_locks = (
                            await sess.execute(
                                text(
                                    "SELECT COUNT(*) FROM pg_locks "
                                    "WHERE locktype = 'advisory' AND objsubid = 1 "
                                    "AND ((classid::bigint << 32) | (objid::bigint & x'ffffffff'::bigint)) = :key"
                                ),
                                {"key": lock_key},
                            )
                        ).scalar_one()
                        assert remaining_locks == 0
                finally:
                    release.set()
                    await dispose_all_tenant_engines()
                    await platform_engine.dispose()

            _run_async(_scenario())
        finally:
            _CONCURRENT_MIGRATION_ENTERED = None
            _CONCURRENT_MIGRATION_RELEASE = None
            _run_async(drop_tenant_database(platform_db_url, tenant_id=tenant_id, tenant_code=code))

    _assert_databases_absent(platform_admin_url, [db_name])


def test_create_tenant_database_three_existing_cases_and_safety_guards(
    platform_admin_url: str,
) -> None:
    """建库原语：新建 + 三种已存在情形（同租户幂等、无标记空库补标记、异租户/非空库报错）+ 系统库/平台库保护。"""
    id_owner = uuid4()
    id_other = uuid4()
    code_match = _random_code("crt_ok")
    code_empty = _random_code("crt_emp")
    code_other_marker = _random_code("crt_oth")
    code_nonempty = _random_code("crt_tbl")
    all_dbs = [
        tenant_database_name(code_match),
        tenant_database_name(code_empty),
        tenant_database_name(code_other_marker),
        tenant_database_name(code_nonempty),
    ]

    with temporary_platform_database(platform_admin_url) as (platform_db_name, platform_db_url):
        try:

            async def _scenario() -> None:
                # 0. 不存在 -> 建库并写入库身份标记
                first = await create_tenant_database(platform_db_url, tenant_id=id_owner, tenant_code=code_match)
                assert first.outcome is CreateTenantDatabaseOutcome.CREATED

                # 1. 已存在且标记属本租户（即便已有用户表） -> 幂等成功且保留数据
                match_engine = create_engine(
                    make_url(platform_db_url).set(database=tenant_database_name(code_match)),
                    poolclass=NullPool,
                )
                try:
                    with match_engine.begin() as conn:
                        conn.execute(text("CREATE TABLE keep_me (v INT PRIMARY KEY)"))
                        conn.execute(text("INSERT INTO keep_me (v) VALUES (42)"))
                finally:
                    match_engine.dispose()

                repeat = await create_tenant_database(platform_db_url, tenant_id=id_owner, tenant_code=code_match)
                assert repeat.outcome is CreateTenantDatabaseOutcome.ALREADY_EXISTS_MATCHED

                match_check = create_engine(
                    make_url(platform_db_url).set(database=tenant_database_name(code_match)),
                    poolclass=NullPool,
                )
                try:
                    with match_check.connect() as conn:
                        assert conn.execute(text("SELECT v FROM keep_me")).scalar_one() == 42
                finally:
                    match_check.dispose()

                # 2. 已存在、无标记且无用户表 -> 补写标记后成功
                admin_engine = create_engine(platform_admin_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
                try:
                    with admin_engine.connect() as conn:
                        conn.execute(text(f'CREATE DATABASE "{tenant_database_name(code_empty)}"'))
                        conn.execute(text(f'CREATE DATABASE "{tenant_database_name(code_other_marker)}"'))
                        marker_other = tenant_identity_marker(id_other)
                        conn.execute(
                            text(
                                f"COMMENT ON DATABASE \"{tenant_database_name(code_other_marker)}\" IS '{marker_other}'"
                            )
                        )
                        conn.execute(text(f'CREATE DATABASE "{tenant_database_name(code_nonempty)}"'))
                finally:
                    admin_engine.dispose()

                backfilled = await create_tenant_database(platform_db_url, tenant_id=id_owner, tenant_code=code_empty)
                assert backfilled.outcome is CreateTenantDatabaseOutcome.COMMENT_BACKFILLED

                # 确认补写的注释已生效
                check_engine = create_engine(platform_admin_url, poolclass=NullPool)
                try:
                    with check_engine.connect() as conn:
                        actual_comment = conn.execute(
                            text(
                                "SELECT pg_catalog.shobj_description(oid, 'pg_database') "
                                "FROM pg_catalog.pg_database WHERE datname = :db"
                            ),
                            {"db": tenant_database_name(code_empty)},
                        ).scalar_one()
                        assert actual_comment == tenant_identity_marker(id_owner)
                finally:
                    check_engine.dispose()

                # 3a. 已存在且标记属于其他租户 -> 失败并报精确中文错误
                with pytest.raises(TenantDatabaseConflictError, match=r"^数据库已存在且不属于该租户$"):
                    await create_tenant_database(platform_db_url, tenant_id=id_owner, tenant_code=code_other_marker)

                # 3b. 已存在、无标记但库内已有用户表 -> 失败并报精确中文错误
                nonempty_engine = create_engine(
                    make_url(platform_db_url).set(database=tenant_database_name(code_nonempty)),
                    poolclass=NullPool,
                )
                try:
                    with nonempty_engine.begin() as conn:
                        conn.execute(text("CREATE TABLE foreign_data (id INT PRIMARY KEY)"))
                finally:
                    nonempty_engine.dispose()

                with pytest.raises(TenantDatabaseConflictError, match=r"^数据库已存在且不属于该租户$"):
                    await create_tenant_database(platform_db_url, tenant_id=id_owner, tenant_code=code_nonempty)

                # 4. 禁止操作系统库与平台库
                for forbidden_db in ("postgres", "template0", "template1", platform_db_name):
                    with pytest.raises(ValueError, match="禁止操作"):
                        await create_tenant_database(
                            platform_db_url,
                            tenant_id=id_owner,
                            tenant_code=code_match,
                            database_name=forbidden_db,
                        )

            _run_async(_scenario())
        finally:
            for db_name in all_dbs:
                _force_drop_database_if_exists(platform_admin_url, db_name)

    _assert_databases_absent(platform_admin_url, all_dbs)

    # 额外验证受控错误映射绝不转发原始异常文本、连接串或口令
    leaked_exc = RuntimeError(
        "could not connect to postgresql+psycopg://admin:TopSecret#99!@db.internal:5432/tenant_x "
        "host=db.internal port=5432 dbname=tenant_x user=admin password=AnotherSecret123"
    )
    sanitized = format_safe_database_error(leaked_exc, prefix="租户库迁移失败")
    assert "TopSecret#99!" not in sanitized
    assert "AnotherSecret123" not in sanitized
    assert "postgresql+psycopg://" not in sanitized
    assert "host=" not in sanitized
    assert "db.internal" not in sanitized
    assert sanitized == "租户库迁移失败（RuntimeError）：未预期的内部异常"


def test_drop_tenant_database_safety_protection_and_engine_disposal(
    platform_admin_url: str,
) -> None:
    """删库原语：先释放引擎；标记匹配才删；标记不符/缺失绝不删；不存在安全返回；系统库/平台库拒绝。"""
    base_head = get_tenant_schema_head()
    id_match = uuid4()
    id_other = uuid4()
    code_missing = _random_code("drp_no")
    code_match = _random_code("drp_ok")
    code_wrong = _random_code("drp_wr")
    code_unmarked = _random_code("drp_un")
    all_dbs = [
        tenant_database_name(code_match),
        tenant_database_name(code_wrong),
        tenant_database_name(code_unmarked),
    ]

    with temporary_platform_database(platform_admin_url) as (platform_db_name, platform_db_url):
        try:

            async def _scenario() -> None:
                platform_engine = create_platform_engine(platform_db_url)
                factory = create_platform_session_factory(platform_engine)
                pool = TenantEnginePool()
                try:
                    # 1. 库不存在 -> 安全返回未删除
                    res_missing = await drop_tenant_database(
                        platform_db_url,
                        tenant_id=id_match,
                        tenant_code=code_missing,
                        engine_pool=pool,
                    )
                    assert res_missing.deleted is False
                    assert res_missing.outcome is DropTenantDatabaseOutcome.NOT_FOUND

                    # 2. 标记匹配且连接池已缓存活跃引擎 -> 先释放引擎再删库
                    await create_tenant_database(platform_db_url, tenant_id=id_match, tenant_code=code_match)
                    async with factory() as sess:
                        await _seed_tenant(
                            sess,
                            tenant_id=id_match,
                            code=code_match,
                            lifecycle_status=TenantLifecycleStatus.READY,
                        )
                    mig = await migrate_tenant(id_match, platform_engine=platform_engine, engine_pool=pool)
                    assert mig.schema_revision == base_head

                    async with (
                        factory() as sess,
                        open_tenant_session(id_match, platform_session=sess, engine_pool=pool) as t_sess,
                    ):
                        assert (await t_sess.execute(text("SELECT 1"))).scalar_one() == 1
                    assert pool.get_engine(id_match) is not None

                    res_dropped = await drop_tenant_database(
                        platform_db_url,
                        tenant_id=id_match,
                        tenant_code=code_match,
                        engine_pool=pool,
                    )
                    assert res_dropped.deleted is True
                    assert res_dropped.outcome is DropTenantDatabaseOutcome.DROPPED
                    assert res_dropped.engine_disposed is True
                    assert pool.get_engine(id_match) is None

                    # 3. 标记属他人 -> 绝不删除，且库与表数据完好
                    await create_tenant_database(platform_db_url, tenant_id=id_other, tenant_code=code_wrong)
                    wrong_engine = create_engine(
                        make_url(platform_db_url).set(database=tenant_database_name(code_wrong)),
                        poolclass=NullPool,
                    )
                    try:
                        with wrong_engine.begin() as conn:
                            conn.execute(text("CREATE TABLE survivor (k TEXT PRIMARY KEY)"))
                            conn.execute(text("INSERT INTO survivor (k) VALUES ('intact_other')"))
                    finally:
                        wrong_engine.dispose()

                    res_wrong = await drop_tenant_database(
                        platform_db_url,
                        tenant_id=id_match,
                        tenant_code=code_wrong,
                        engine_pool=pool,
                    )
                    assert res_wrong.deleted is False
                    assert res_wrong.outcome is DropTenantDatabaseOutcome.IDENTITY_MISMATCH

                    wrong_verify = create_engine(
                        make_url(platform_db_url).set(database=tenant_database_name(code_wrong)),
                        poolclass=NullPool,
                    )
                    try:
                        with wrong_verify.connect() as conn:
                            assert conn.execute(text("SELECT k FROM survivor")).scalar_one() == "intact_other"
                    finally:
                        wrong_verify.dispose()

                    # 4. 无标记库 -> 绝不删除，且库与表数据完好
                    admin_engine = create_engine(platform_admin_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
                    try:
                        with admin_engine.connect() as conn:
                            conn.execute(text(f'CREATE DATABASE "{tenant_database_name(code_unmarked)}"'))
                    finally:
                        admin_engine.dispose()

                    unmarked_engine = create_engine(
                        make_url(platform_db_url).set(database=tenant_database_name(code_unmarked)),
                        poolclass=NullPool,
                    )
                    try:
                        with unmarked_engine.begin() as conn:
                            conn.execute(text("CREATE TABLE survivor (k TEXT PRIMARY KEY)"))
                            conn.execute(text("INSERT INTO survivor (k) VALUES ('intact_unmarked')"))
                    finally:
                        unmarked_engine.dispose()

                    res_unmarked = await drop_tenant_database(
                        platform_db_url,
                        tenant_id=id_match,
                        tenant_code=code_unmarked,
                        engine_pool=pool,
                    )
                    assert res_unmarked.deleted is False
                    assert res_unmarked.outcome is DropTenantDatabaseOutcome.IDENTITY_MISMATCH

                    unmarked_verify = create_engine(
                        make_url(platform_db_url).set(database=tenant_database_name(code_unmarked)),
                        poolclass=NullPool,
                    )
                    try:
                        with unmarked_verify.connect() as conn:
                            assert conn.execute(text("SELECT k FROM survivor")).scalar_one() == "intact_unmarked"
                    finally:
                        unmarked_verify.dispose()

                    # 5. 拒绝删除系统库或平台库
                    for forbidden_db in ("postgres", "template0", "template1", platform_db_name):
                        with pytest.raises(ValueError, match="禁止操作"):
                            await drop_tenant_database(
                                platform_db_url,
                                tenant_id=id_match,
                                tenant_code=code_match,
                                database_name=forbidden_db,
                                engine_pool=pool,
                            )
                finally:
                    await pool.dispose_all()
                    await platform_engine.dispose()

            _run_async(_scenario())
        finally:
            for db_name in all_dbs:
                _force_drop_database_if_exists(platform_admin_url, db_name)

    _assert_databases_absent(platform_admin_url, all_dbs)


def test_disabled_provisioning_failed_invariants_and_identity_mismatch_blocked(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """停用/开通中/开通失败状态不变量、按编码升序跳过规则，以及库身份标记不符拒绝迁移。"""
    id_dis = uuid4()
    id_prov = uuid4()
    id_fail = uuid4()
    id_bad_marker = uuid4()
    id_stranger = uuid4()

    code_dis = _random_code("a_dis")
    code_prov = _random_code("b_prv")
    code_fail = _random_code("c_fal")
    code_bad_marker = _random_code("d_bad")
    all_dbs = [
        tenant_database_name(code_dis),
        tenant_database_name(code_prov),
        tenant_database_name(code_fail),
        tenant_database_name(code_bad_marker),
    ]

    extra_cfg, extra_head = _build_test_alembic_config_with_extra_revision(
        tmp_path,
        revision_id="9900aabbcc03",
        upgrade_body='    op.create_table("test_inv_tbl", sa.Column("id", sa.Integer(), primary_key=True))',
        downgrade_body='    op.drop_table("test_inv_tbl")',
    )

    with temporary_platform_database(platform_admin_url) as (_platform_db, platform_db_url):
        try:

            async def _scenario() -> None:
                platform_engine = create_platform_engine(platform_db_url)
                factory = create_platform_session_factory(platform_engine)
                try:
                    # 建库：dis、prov、fail 归属正确；bad_marker 归属 id_stranger（故意错配）
                    await create_tenant_database(platform_db_url, tenant_id=id_dis, tenant_code=code_dis)
                    await create_tenant_database(platform_db_url, tenant_id=id_prov, tenant_code=code_prov)
                    await create_tenant_database(platform_db_url, tenant_id=id_fail, tenant_code=code_fail)
                    await create_tenant_database(platform_db_url, tenant_id=id_stranger, tenant_code=code_bad_marker)

                    async with factory() as sess:
                        await _seed_tenant(
                            sess, tenant_id=id_dis, code=code_dis, lifecycle_status=TenantLifecycleStatus.DISABLED
                        )
                        await _seed_tenant(
                            sess, tenant_id=id_prov, code=code_prov, lifecycle_status=TenantLifecycleStatus.PROVISIONING
                        )
                        await _seed_tenant(
                            sess, tenant_id=id_fail, code=code_fail, lifecycle_status=TenantLifecycleStatus.FAILED
                        )
                        await _seed_tenant(
                            sess,
                            tenant_id=id_bad_marker,
                            code=code_bad_marker,
                            lifecycle_status=TenantLifecycleStatus.READY,
                        )

                    # 在 disabled 库预置冲突表制造真实失败
                    dis_engine = create_engine(
                        make_url(platform_db_url).set(database=tenant_database_name(code_dis)),
                        poolclass=NullPool,
                    )
                    try:
                        with dis_engine.begin() as conn:
                            conn.execute(text("CREATE TABLE test_inv_tbl (id INT PRIMARY KEY)"))
                    finally:
                        dis_engine.dispose()

                    # 1. migrate_all_tenants：按编码顺序执行，跳过 provisioning / failed，单个失败不中断后续
                    batch = await migrate_all_tenants(platform_engine=platform_engine, alembic_config=extra_cfg)
                    assert [item.tenant_code for item in batch.results] == [code_dis, code_bad_marker]
                    assert [item.tenant_code for item in batch.skipped] == [code_prov, code_fail]
                    assert batch.all_succeeded is False

                    # disabled 失败后保持 disabled，migration_status = failed
                    dis_res = batch.results[0]
                    assert dis_res.outcome is TenantMigrationOutcome.FAILED
                    assert dis_res.lifecycle_status is TenantLifecycleStatus.DISABLED
                    assert dis_res.migration_status is TenantMigrationStatus.FAILED

                    # 库身份标记不符：拒绝迁移、ready -> maintenance，且未在错库建表
                    bad_res = batch.results[1]
                    assert bad_res.outcome is TenantMigrationOutcome.FAILED
                    assert bad_res.lifecycle_status is TenantLifecycleStatus.MAINTENANCE
                    assert bad_res.error_message is not None
                    assert "租户库身份核对失败" in bad_res.error_message

                    bad_check = create_engine(
                        make_url(platform_db_url).set(database=tenant_database_name(code_bad_marker)),
                        poolclass=NullPool,
                    )
                    try:
                        with bad_check.connect() as conn:
                            assert conn.execute(text("SELECT to_regclass('alembic_version')")).scalar_one() is None
                    finally:
                        bad_check.dispose()

                    # 2. 移除 disabled 冲突后迁移成功：生命周期仍保持 disabled（不写恢复审计）
                    dis_fix = create_engine(
                        make_url(platform_db_url).set(database=tenant_database_name(code_dis)),
                        poolclass=NullPool,
                    )
                    try:
                        with dis_fix.begin() as conn:
                            conn.execute(text("DROP TABLE test_inv_tbl"))
                    finally:
                        dis_fix.dispose()

                    dis_ok = await migrate_tenant(id_dis, platform_engine=platform_engine, alembic_config=extra_cfg)
                    assert dis_ok.outcome is TenantMigrationOutcome.SUCCEEDED
                    assert dis_ok.schema_revision == extra_head
                    assert dis_ok.lifecycle_status is TenantLifecycleStatus.DISABLED
                    assert dis_ok.recovered_from_maintenance is False

                    # 3. 单独调用 migrate_tenant 失败时不改变 provisioning / failed 生命周期
                    for tid, code, expected_lc in (
                        (id_prov, code_prov, TenantLifecycleStatus.PROVISIONING),
                        (id_fail, code_fail, TenantLifecycleStatus.FAILED),
                    ):
                        t_eng = create_engine(
                            make_url(platform_db_url).set(database=tenant_database_name(code)),
                            poolclass=NullPool,
                        )
                        try:
                            with t_eng.begin() as conn:
                                conn.execute(text("CREATE TABLE test_inv_tbl (id INT PRIMARY KEY)"))
                        finally:
                            t_eng.dispose()

                        res = await migrate_tenant(
                            tid,
                            platform_engine=platform_engine,
                            alembic_config=extra_cfg,
                            allow_provisioning=True,
                        )
                        assert res.outcome is TenantMigrationOutcome.FAILED
                        assert res.lifecycle_status is expected_lc
                        assert res.migration_status is TenantMigrationStatus.FAILED

                    # 验证审计：disabled 与 bad_marker 各记一条失败，provisioning/failed 不记，且无恢复审计
                    async with factory() as sess:
                        audits = (await sess.execute(select(PlatformAuditLog))).scalars().all()
                        failed_targets = {
                            row.target_id for row in audits if row.action == AuditAction.TENANT_MIGRATION_FAILED.value
                        }
                        recovered_rows = [
                            row for row in audits if row.action == AuditAction.TENANT_MIGRATION_RECOVERED.value
                        ]
                        assert failed_targets == {str(id_dis), str(id_bad_marker)}
                        assert recovered_rows == []
                finally:
                    await dispose_all_tenant_engines()
                    await platform_engine.dispose()

            _run_async(_scenario())
        finally:
            for db_name in all_dbs:
                _force_drop_database_if_exists(platform_admin_url, db_name)

    _assert_databases_absent(platform_admin_url, all_dbs)


def test_tenants_migrate_requires_platform_head_before_loading_config(platform_admin_url: str) -> None:
    with temporary_platform_database(platform_admin_url, use_template=False) as (_, url):
        settings = _make_settings(url)
        with create_engine(url, poolclass=NullPool).begin() as conn:
            cfg = Config(str(ALEMBIC_INI), ini_section="platform")
            cfg.attributes["connection"] = conn
            command.downgrade(cfg, "e1f23456789a")
        for args in ([], ["--tenant", "alpha"]):
            out, err = io.StringIO(), io.StringIO()
            assert cli_main(["tenants", "migrate", *args], settings=settings, stdout=out, stderr=err) == 1
            assert not out.getvalue()
            assert "请先执行平台库迁移" in err.getvalue()
            assert get_platform_schema_head() in err.getvalue()
            assert "e1f23456789a" in err.getvalue()

        with create_engine(url, poolclass=NullPool).begin() as conn:
            conn.exec_driver_sql("DROP TABLE alembic_version, platform_config_state")
        err = io.StringIO()
        assert cli_main(["tenants", "migrate"], settings=settings, stderr=err) == 1
        assert "未找到 alembic_version 表" in err.getvalue()
        assert "请先执行平台库迁移" in err.getvalue()


def test_tenants_migrate_cli_errors_redaction_and_real_subprocess(
    platform_admin_url: str,
) -> None:
    """CLI 错误分支（不存在编码/非法格式/未知参数不回显）与真实子进程执行验证。"""
    base_head = get_tenant_schema_head()
    code = _random_code("sub_cli")
    tenant_id = uuid4()
    db_name = tenant_database_name(code)
    expected_os_user = _real_os_user()

    with temporary_platform_database(platform_admin_url) as (_platform_db, platform_db_url):
        settings = _make_settings(platform_db_url)
        forbidden = _collect_forbidden_url_fragments(platform_db_url)
        try:
            # 1. 指定不存在租户编码 / 非法编码 -> 非 0 退出码与中文提示
            out_nf, err_nf = io.StringIO(), io.StringIO()
            rc_nf = cli_main(
                ["tenants", "migrate", "--tenant", "not_existing_code"],
                settings=settings,
                stdout=out_nf,
                stderr=err_nf,
            )
            assert rc_nf == 1
            assert "未找到编码为 not_existing_code 的租户" in err_nf.getvalue()

            out_bad, err_bad = io.StringIO(), io.StringIO()
            rc_bad = cli_main(
                ["tenants", "migrate", "--tenant", "INVALID-UPPER"],
                settings=settings,
                stdout=out_bad,
                stderr=err_bad,
            )
            assert rc_bad == 1
            assert "租户编码格式无效" in err_bad.getvalue()

            # 2. 未知参数与子命令绝不回显敏感哨兵值
            for argv, canary in (
                (["tenants", "migrate", "--password", "CANARY_MIG_PWD_777"], "CANARY_MIG_PWD_777"),
                (["tenants", "CANARY_TENANT_SUB_888"], "CANARY_TENANT_SUB_888"),
            ):
                out_c, err_c = io.StringIO(), io.StringIO()
                rc_c = cli_main(argv, settings=settings, stdout=out_c, stderr=err_c)
                assert rc_c == 2
                assert canary not in out_c.getvalue()
                assert canary not in err_c.getvalue()
                assert "参数错误：" in err_c.getvalue()

            # 3. 真实子进程运行 python -m app.cli tenants migrate（使用真实 migrations/tenant 且伪造 USER 环境变量）
            async def _prepare_maintenance_tenant() -> None:
                platform_engine = create_platform_engine(platform_db_url)
                factory = create_platform_session_factory(platform_engine)
                try:
                    await create_tenant_database(platform_db_url, tenant_id=tenant_id, tenant_code=code)
                    async with factory() as sess:
                        await _seed_tenant(
                            sess,
                            tenant_id=tenant_id,
                            code=code,
                            lifecycle_status=TenantLifecycleStatus.MAINTENANCE,
                            migration_status=TenantMigrationStatus.FAILED,
                        )
                finally:
                    await platform_engine.dispose()

            _run_async(_prepare_maintenance_tenant())

            env = {
                **os.environ,
                "PLATFORM_DATABASE_URL": platform_db_url,
                "MIGRATION_DATABASE_URL": platform_db_url,
                "TOKEN_SIGNING_KEY": secrets.token_hex(32),
                "CONFIG_ENCRYPTION_KEY": generate_encryption_key(),
                "APP_ENV": "test",
                "USER": "spoofed_env_user",
                "LOGNAME": "spoofed_logname",
            }
            proc = subprocess.run(
                [sys.executable, "-m", "app.cli", "tenants", "migrate"],
                cwd=BACKEND_DIR,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            assert proc.returncode == 0, f"stdout={proc.stdout!r}\nstderr={proc.stderr!r}"
            assert code in proc.stdout
            assert base_head in proc.stdout
            assert "已从维护中恢复为已就绪" in proc.stdout
            _assert_no_secrets_in_text(proc.stdout + proc.stderr, forbidden)

            # 核查审计使用真实 UID 解析的 os_user，而非伪造的环境变量 USER
            async def _check_cli_audit() -> None:
                platform_engine = create_platform_engine(platform_db_url)
                factory = create_platform_session_factory(platform_engine)
                try:
                    async with factory() as sess:
                        tenant = await sess.get(Tenant, tenant_id)
                        assert tenant is not None
                        assert tenant.schema_revision == base_head
                        assert tenant.lifecycle_status is TenantLifecycleStatus.READY
                        assert tenant.migration_status is TenantMigrationStatus.COMPLETED

                        audit = (
                            await sess.execute(
                                select(PlatformAuditLog).where(
                                    PlatformAuditLog.action == AuditAction.TENANT_MIGRATION_RECOVERED.value
                                )
                            )
                        ).scalar_one()
                        assert audit.actor_type is AuditActorType.CLI
                        assert audit.actor_description == f"os_user={expected_os_user}"
                        assert audit.detail["os_user"] == expected_os_user
                        assert "spoofed_env_user" not in json.dumps(audit.detail, ensure_ascii=False)
                finally:
                    await platform_engine.dispose()

            _run_async(_check_cli_audit())
        finally:
            _run_async(drop_tenant_database(platform_db_url, tenant_id=tenant_id, tenant_code=code))

    _assert_databases_absent(platform_admin_url, [db_name])


def _count_advisory_lock_sync(db_url: str, lock_key: int) -> int:
    eng = create_engine(db_url, poolclass=NullPool)
    try:
        with eng.connect() as conn:
            return int(
                conn.execute(
                    text(
                        "SELECT COUNT(*) FROM pg_locks "
                        "WHERE locktype = 'advisory' AND objsubid = 1 "
                        "AND ((classid::bigint << 32) | (objid::bigint & x'ffffffff'::bigint)) = :key"
                    ),
                    {"key": lock_key},
                ).scalar_one()
            )
    finally:
        eng.dispose()


def test_regression_1_in_process_concurrent_migrate_serializes_alembic_and_recovers_after_error(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """【复核项 1】同进程并发 migrate_tenant(A)/migrate_tenant(B) 串行使用 Alembic 全局代理，互不串库且异常后可恢复。"""
    code_a = _random_code("ser_a")
    code_b = _random_code("ser_b")
    id_a = uuid4()
    id_b = uuid4()
    db_a = tenant_database_name(code_a)
    db_b = tenant_database_name(code_b)

    cfg_a, head_a = _build_test_alembic_config_with_extra_revision(
        tmp_path,
        revision_id="9900aabbcc11",
        upgrade_body=(
            "    import time\n"
            "    import tests.db.test_tenancy_database_and_migrator as mod\n"
            "    start_ns = time.monotonic_ns()\n"
            "    conn = op.get_bind()\n"
            '    actual_db = conn.execute(sa.text("SELECT current_database()")).scalar_one()\n'
            '    op.create_table("only_in_tenant_a", sa.Column("id", sa.Integer(), primary_key=True))\n'
            "    time.sleep(0.15)\n"
            "    end_ns = time.monotonic_ns()\n"
            "    with mod._SERIAL_TRACE_LOCK:\n"
            '        mod._SERIAL_TRACE.append(("A", str(actual_db), start_ns, end_ns))'
        ),
    )
    cfg_b, head_b = _build_test_alembic_config_with_extra_revision(
        tmp_path,
        revision_id="9900aabbcc12",
        upgrade_body=(
            "    import time\n"
            "    import tests.db.test_tenancy_database_and_migrator as mod\n"
            "    start_ns = time.monotonic_ns()\n"
            "    conn = op.get_bind()\n"
            '    actual_db = conn.execute(sa.text("SELECT current_database()")).scalar_one()\n'
            '    op.create_table("only_in_tenant_b", sa.Column("id", sa.Integer(), primary_key=True))\n'
            "    time.sleep(0.15)\n"
            "    end_ns = time.monotonic_ns()\n"
            "    with mod._SERIAL_TRACE_LOCK:\n"
            '        mod._SERIAL_TRACE.append(("B", str(actual_db), start_ns, end_ns))'
        ),
    )

    # 异常恢复子场景：A 修订抛错退出后，同批次并发的 B 新修订仍须正常成功
    cfg_a_fail, _ = _build_test_alembic_config_with_extra_revision(
        tmp_path,
        revision_id="9900aabbcc13",
        upgrade_body=('    import time\n    time.sleep(0.05)\n    op.execute(sa.text("SELECT 1 / 0"))'),
    )
    # 接在 head_b 之后的 B 下一修订
    b_next_dir = tmp_path / f"tenant_migrations_b_next_{uuid4().hex[:6]}"
    shutil.copytree(Path(str(cfg_b.get_main_option("script_location"))), b_next_dir)
    head_b_next = "9900aabbcc14"
    (b_next_dir / "versions" / f"20261204_{head_b_next}_b_next.py").write_text(
        f'''"""B 下一修订"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "{head_b_next}"
down_revision: str | Sequence[str] | None = "{head_b}"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table("only_in_tenant_b_step2", sa.Column("id", sa.Integer(), primary_key=True))


def downgrade() -> None:
    op.drop_table("only_in_tenant_b_step2")
''',
        encoding="utf-8",
    )
    cfg_b_next = Config()
    cfg_b_next.set_main_option("script_location", str(b_next_dir))
    cfg_b_next.set_main_option("prepend_sys_path", str(BACKEND_DIR))
    cfg_b_next.set_main_option("path_separator", "os")

    with temporary_platform_database(platform_admin_url) as (_platform_db, platform_db_url):
        _SERIAL_TRACE.clear()
        try:

            async def _scenario() -> None:
                platform_engine = create_platform_engine(platform_db_url)
                factory = create_platform_session_factory(platform_engine)
                try:
                    await create_tenant_database(platform_db_url, tenant_id=id_a, tenant_code=code_a)
                    await create_tenant_database(platform_db_url, tenant_id=id_b, tenant_code=code_b)
                    async with factory() as sess:
                        await _seed_tenant(
                            sess, tenant_id=id_a, code=code_a, lifecycle_status=TenantLifecycleStatus.READY
                        )
                        await _seed_tenant(
                            sess, tenant_id=id_b, code=code_b, lifecycle_status=TenantLifecycleStatus.READY
                        )

                    res_a, res_b = await asyncio.gather(
                        migrate_tenant(id_a, platform_engine=platform_engine, alembic_config=cfg_a),
                        migrate_tenant(id_b, platform_engine=platform_engine, alembic_config=cfg_b),
                    )
                    assert res_a.outcome is TenantMigrationOutcome.SUCCEEDED
                    assert res_b.outcome is TenantMigrationOutcome.SUCCEEDED
                    assert res_a.schema_revision == head_a
                    assert res_b.schema_revision == head_b

                    # 两次 upgrade 必须严格按各自目标库执行且执行区间不重叠
                    assert len(_SERIAL_TRACE) == 2
                    by_label = {
                        label: (actual_db, start_ns, end_ns) for label, actual_db, start_ns, end_ns in _SERIAL_TRACE
                    }
                    assert by_label["A"][0] == db_a
                    assert by_label["B"][0] == db_b
                    ordered = sorted(_SERIAL_TRACE, key=lambda item: item[2])
                    assert ordered[0][3] <= ordered[1][2], f"同进程并发 Alembic 执行区间发生重叠：{_SERIAL_TRACE}"

                    # 核对两库表隔离及各自的 alembic_version
                    for target_db, expected_tbl, forbidden_tbl, expected_rev in (
                        (db_a, "only_in_tenant_a", "only_in_tenant_b", head_a),
                        (db_b, "only_in_tenant_b", "only_in_tenant_a", head_b),
                    ):
                        eng = create_engine(make_url(platform_db_url).set(database=target_db), poolclass=NullPool)
                        try:
                            with eng.connect() as conn:
                                assert (
                                    conn.execute(text(f"SELECT to_regclass('{expected_tbl}')")).scalar_one()
                                    == expected_tbl
                                )
                                assert conn.execute(text(f"SELECT to_regclass('{forbidden_tbl}')")).scalar_one() is None
                                rev = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
                                assert rev == expected_rev
                        finally:
                            eng.dispose()

                    # 异常恢复：将 A 降级到基础修订后故意执行失败修订，同时并发升级 B 到下一修订
                    res_a2, res_b2 = await asyncio.gather(
                        migrate_tenant(id_a, platform_engine=platform_engine, alembic_config=cfg_a_fail),
                        migrate_tenant(id_b, platform_engine=platform_engine, alembic_config=cfg_b_next),
                    )
                    assert res_a2.outcome is TenantMigrationOutcome.FAILED
                    assert res_b2.outcome is TenantMigrationOutcome.SUCCEEDED
                    assert res_b2.schema_revision == head_b_next
                finally:
                    await dispose_all_tenant_engines()
                    await platform_engine.dispose()

            _run_async(_scenario())
        finally:
            _SERIAL_TRACE.clear()
            _run_async(drop_tenant_database(platform_db_url, tenant_id=id_a, tenant_code=code_a))
            _run_async(drop_tenant_database(platform_db_url, tenant_id=id_b, tenant_code=code_b))

    _assert_databases_absent(platform_admin_url, [db_a, db_b])


def test_regression_2_cancel_during_ddl_keeps_advisory_lock_until_thread_exits(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """【复核项 2】慢 DDL 运行期取消调用协程：DDL 线程退出前持续占锁，退出后锁释放、状态确定且可续跑。"""
    global _CANCEL_ENTERED, _CANCEL_RELEASE

    code_ok = _random_code("cnc_ok")
    code_fail = _random_code("cnc_fl")
    id_ok = uuid4()
    id_fail = uuid4()
    db_ok = tenant_database_name(code_ok)
    db_fail = tenant_database_name(code_fail)

    slow_ok_cfg, slow_ok_head = _build_test_alembic_config_with_extra_revision(
        tmp_path,
        revision_id="9900aabbcc21",
        upgrade_body=(
            "    import tests.db.test_tenancy_database_and_migrator as mod\n"
            "    assert mod._CANCEL_ENTERED is not None and mod._CANCEL_RELEASE is not None\n"
            "    mod._CANCEL_ENTERED.set()\n"
            "    assert mod._CANCEL_RELEASE.wait(timeout=15)\n"
            '    op.create_table("test_cancel_done", sa.Column("id", sa.Integer(), primary_key=True))'
        ),
    )
    slow_fail_cfg, slow_fail_head = _build_test_alembic_config_with_extra_revision(
        tmp_path,
        revision_id="9900aabbcc22",
        upgrade_body=(
            "    import tests.db.test_tenancy_database_and_migrator as mod\n"
            "    assert mod._CANCEL_ENTERED is not None and mod._CANCEL_RELEASE is not None\n"
            "    mod._CANCEL_ENTERED.set()\n"
            "    assert mod._CANCEL_RELEASE.wait(timeout=15)\n"
            '    op.create_table("test_cancel_conflict", sa.Column("id", sa.Integer(), primary_key=True))'
        ),
    )

    with temporary_platform_database(platform_admin_url) as (_platform_db, platform_db_url):
        try:

            async def _scenario() -> None:
                global _CANCEL_ENTERED, _CANCEL_RELEASE
                platform_engine = create_platform_engine(platform_db_url)
                factory = create_platform_session_factory(platform_engine)
                try:
                    await create_tenant_database(platform_db_url, tenant_id=id_ok, tenant_code=code_ok)
                    await create_tenant_database(platform_db_url, tenant_id=id_fail, tenant_code=code_fail)
                    async with factory() as sess:
                        await _seed_tenant(
                            sess, tenant_id=id_ok, code=code_ok, lifecycle_status=TenantLifecycleStatus.READY
                        )
                        await _seed_tenant(
                            sess, tenant_id=id_fail, code=code_fail, lifecycle_status=TenantLifecycleStatus.READY
                        )
                    await migrate_tenant(id_ok, platform_engine=platform_engine)
                    await migrate_tenant(id_fail, platform_engine=platform_engine)

                    # 场景 A：DDL 运行期间取消协程 -> DDL 线程仍运行时锁持续占用，DDL 成功后状态收尾为 completed
                    entered_1 = threading.Event()
                    release_1 = threading.Event()
                    _CANCEL_ENTERED = entered_1
                    _CANCEL_RELEASE = release_1
                    lock_key_ok = tenant_migration_lock_key(id_ok)

                    task_1 = asyncio.create_task(
                        migrate_tenant(id_ok, platform_engine=platform_engine, alembic_config=slow_ok_cfg)
                    )
                    assert await asyncio.to_thread(entered_1.wait, 15.0)

                    task_1.cancel()
                    await asyncio.sleep(0.1)
                    assert not task_1.done()
                    assert _count_advisory_lock_sync(platform_db_url, lock_key_ok) == 1

                    # 并发重入仍看到“迁移进行中”
                    probe_in_prog = await migrate_tenant(
                        id_ok, platform_engine=platform_engine, alembic_config=slow_ok_cfg
                    )
                    assert probe_in_prog.outcome is TenantMigrationOutcome.IN_PROGRESS

                    release_1.set()
                    with pytest.raises(asyncio.CancelledError):
                        await task_1

                    assert _count_advisory_lock_sync(platform_db_url, lock_key_ok) == 0
                    async with factory() as sess:
                        row_ok = await sess.get(Tenant, id_ok, populate_existing=True)
                        assert row_ok is not None
                        assert row_ok.migration_status is TenantMigrationStatus.COMPLETED
                        assert row_ok.schema_revision == slow_ok_head
                        assert row_ok.lifecycle_status is TenantLifecycleStatus.READY

                    # 场景 B：预置冲突表使 DDL 在取消后失败 -> 锁释放、状态收尾为 maintenance/failed，修复后可正常续跑
                    fail_eng = create_engine(make_url(platform_db_url).set(database=db_fail), poolclass=NullPool)
                    try:
                        with fail_eng.begin() as conn:
                            conn.execute(text("CREATE TABLE test_cancel_conflict (id INT PRIMARY KEY)"))
                    finally:
                        fail_eng.dispose()

                    entered_2 = threading.Event()
                    release_2 = threading.Event()
                    _CANCEL_ENTERED = entered_2
                    _CANCEL_RELEASE = release_2
                    lock_key_fail = tenant_migration_lock_key(id_fail)

                    task_2 = asyncio.create_task(
                        migrate_tenant(id_fail, platform_engine=platform_engine, alembic_config=slow_fail_cfg)
                    )
                    assert await asyncio.to_thread(entered_2.wait, 15.0)
                    task_2.cancel()
                    await asyncio.sleep(0.1)
                    assert _count_advisory_lock_sync(platform_db_url, lock_key_fail) == 1

                    release_2.set()
                    with pytest.raises(asyncio.CancelledError):
                        await task_2

                    assert _count_advisory_lock_sync(platform_db_url, lock_key_fail) == 0
                    async with factory() as sess:
                        row_fail = await sess.get(Tenant, id_fail, populate_existing=True)
                        assert row_fail is not None
                        assert row_fail.migration_status is TenantMigrationStatus.FAILED
                        assert row_fail.lifecycle_status is TenantLifecycleStatus.MAINTENANCE

                    # 删除冲突并续跑 -> 正常恢复已就绪
                    fix_eng = create_engine(make_url(platform_db_url).set(database=db_fail), poolclass=NullPool)
                    try:
                        with fix_eng.begin() as conn:
                            conn.execute(text("DROP TABLE test_cancel_conflict"))
                    finally:
                        fix_eng.dispose()

                    resumed = await migrate_tenant(
                        id_fail, platform_engine=platform_engine, alembic_config=slow_fail_cfg
                    )
                    assert resumed.outcome is TenantMigrationOutcome.SUCCEEDED
                    assert resumed.schema_revision == slow_fail_head
                    assert resumed.lifecycle_status is TenantLifecycleStatus.READY
                    assert resumed.recovered_from_maintenance is True
                finally:
                    if _CANCEL_RELEASE is not None:
                        _CANCEL_RELEASE.set()
                    _CANCEL_ENTERED = None
                    _CANCEL_RELEASE = None
                    await dispose_all_tenant_engines()
                    await platform_engine.dispose()

            _run_async(_scenario())
        finally:
            _run_async(drop_tenant_database(platform_db_url, tenant_id=id_ok, tenant_code=code_ok))
            _run_async(drop_tenant_database(platform_db_url, tenant_id=id_fail, tenant_code=code_fail))

    _assert_databases_absent(platform_admin_url, [db_ok, db_fail])


def test_regression_3_concurrent_db_lifecycle_lock_and_same_conn_identity_check(
    platform_admin_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """【复核项 3】同名库跨进程咨询锁（并发认领空库仅一胜出、迟到删库不伤重建新库）+ DDL 物理连接内二次核对标记。"""
    code_claim = _random_code("clm_r")
    code_rebuild = _random_code("reb_r")
    code_swap = _random_code("swp_r")
    db_claim = tenant_database_name(code_claim)
    db_rebuild = tenant_database_name(code_rebuild)
    db_swap = tenant_database_name(code_swap)
    all_dbs = [db_claim, db_rebuild, db_swap]

    id_1 = uuid4()
    id_2 = uuid4()
    id_old = uuid4()
    id_new = uuid4()
    id_swap_owner = uuid4()
    id_swap_stranger = uuid4()

    extra_cfg, _ = _build_test_alembic_config_with_extra_revision(
        tmp_path,
        revision_id="9900aabbcc31",
        upgrade_body='    op.create_table("should_not_exist_on_swap", sa.Column("id", sa.Integer(), primary_key=True))',
    )

    with temporary_platform_database(platform_admin_url) as (_platform_db, platform_db_url):
        try:

            async def _scenario() -> None:
                platform_engine = create_platform_engine(platform_db_url)
                factory = create_platform_session_factory(platform_engine)
                try:
                    # 3a. 同编码不同 tenant_id 并发竞争同一无标记空库 -> 严格只有一个成功归属
                    admin_eng = create_engine(platform_admin_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
                    try:
                        with admin_eng.connect() as conn:
                            conn.execute(text(f'CREATE DATABASE "{db_claim}"'))
                    finally:
                        admin_eng.dispose()

                    outcomes = await asyncio.gather(
                        create_tenant_database(platform_db_url, tenant_id=id_1, tenant_code=code_claim),
                        create_tenant_database(platform_db_url, tenant_id=id_2, tenant_code=code_claim),
                        return_exceptions=True,
                    )
                    successes = [item for item in outcomes if not isinstance(item, BaseException)]
                    conflicts = [item for item in outcomes if isinstance(item, TenantDatabaseConflictError)]
                    assert len(successes) == 1
                    assert len(conflicts) == 1
                    assert successes[0].outcome is CreateTenantDatabaseOutcome.COMMENT_BACKFILLED
                    assert str(conflicts[0]) == "数据库已存在且不属于该租户"
                    assert _count_advisory_lock_sync(platform_db_url, tenant_database_lock_key(db_claim)) == 0

                    # 3b. 真实交错：旧删库已核对匹配标记且持有库名咨询锁、尚未执行 DROP 时，
                    #     并发发起另一旧删库与同名重建，独立连接验证二者均被同一库名咨询锁阻塞，
                    #     放行后新库归属与新库数据完好保留
                    await create_tenant_database(platform_db_url, tenant_id=id_old, tenant_code=code_rebuild)
                    import app.tenancy.database as database_mod

                    db_lock_key = tenant_database_lock_key(db_rebuild)
                    orig_db_dispose = database_mod.dispose_tenant_engine
                    old_dispose_calls = 0
                    entered_in_lock_dispose = asyncio.Event()
                    allow_drop_proceed = asyncio.Event()

                    async def _pause_inside_drop_lock(
                        tid: UUID,
                        *,
                        engine_pool: TenantEnginePool | None = None,
                    ) -> bool:
                        nonlocal old_dispose_calls
                        res = await orig_db_dispose(tid, engine_pool=engine_pool)
                        if tid == id_old:
                            old_dispose_calls += 1
                            # 第 2 次调用位于 pg_advisory_lock 内部、核对标记匹配之后、DROP DATABASE 之前
                            if old_dispose_calls == 2:
                                entered_in_lock_dispose.set()
                                await allow_drop_proceed.wait()
                        return res

                    monkeypatch.setattr(database_mod, "dispose_tenant_engine", _pause_inside_drop_lock)
                    drop_1_task = asyncio.create_task(
                        drop_tenant_database(platform_db_url, tenant_id=id_old, tenant_code=code_rebuild)
                    )
                    await asyncio.wait_for(entered_in_lock_dispose.wait(), timeout=10.0)

                    # 并发安排第二个旧删库与新租户同名重建
                    drop_2_task = asyncio.create_task(
                        drop_tenant_database(platform_db_url, tenant_id=id_old, tenant_code=code_rebuild)
                    )
                    rebuild_task = asyncio.create_task(
                        create_tenant_database(platform_db_url, tenant_id=id_new, tenant_code=code_rebuild)
                    )

                    # 在独立连接上核实：1 个已授予锁 + 2 个等待中的同目标库名咨询锁请求
                    def _count_db_locks() -> tuple[int, int]:
                        eng = create_engine(platform_db_url, poolclass=NullPool)
                        try:
                            with eng.connect() as conn:
                                row = conn.execute(
                                    text(
                                        "SELECT "
                                        "  COUNT(*) FILTER (WHERE granted), "
                                        "  COUNT(*) FILTER (WHERE NOT granted) "
                                        "FROM pg_locks "
                                        "WHERE locktype = 'advisory' AND objsubid = 1 "
                                        "AND ((classid::bigint << 32) | (objid::bigint & x'ffffffff'::bigint)) = :key"
                                    ),
                                    {"key": db_lock_key},
                                ).one()
                                return int(row[0]), int(row[1])
                        finally:
                            eng.dispose()

                    deadline = asyncio.get_running_loop().time() + 10.0
                    granted_cnt, waiting_cnt = 0, 0
                    while asyncio.get_running_loop().time() < deadline:
                        granted_cnt, waiting_cnt = await asyncio.to_thread(_count_db_locks)
                        if granted_cnt == 1 and waiting_cnt == 2:
                            break
                        await asyncio.sleep(0.05)

                    assert granted_cnt == 1
                    assert waiting_cnt == 2
                    assert not drop_2_task.done()
                    assert not rebuild_task.done()

                    allow_drop_proceed.set()
                    drop_1_res, drop_2_res, rebuild_res = await asyncio.gather(
                        drop_1_task,
                        drop_2_task,
                        rebuild_task,
                    )
                    monkeypatch.setattr(database_mod, "dispose_tenant_engine", orig_db_dispose)

                    assert drop_1_res.deleted is True
                    assert drop_2_res.deleted is False
                    assert drop_2_res.outcome in (
                        DropTenantDatabaseOutcome.NOT_FOUND,
                        DropTenantDatabaseOutcome.IDENTITY_MISMATCH,
                    )
                    assert rebuild_res.outcome is CreateTenantDatabaseOutcome.CREATED
                    assert _count_advisory_lock_sync(platform_db_url, db_lock_key) == 0

                    # 新库归属准确且写入数据完好，再发迟到旧删库仍被拒绝
                    new_db_eng = create_engine(make_url(platform_db_url).set(database=db_rebuild), poolclass=NullPool)
                    try:
                        with new_db_eng.begin() as conn:
                            conn.execute(text("CREATE TABLE precious_data (v TEXT PRIMARY KEY)"))
                            conn.execute(text("INSERT INTO precious_data (v) VALUES ('new_owner_intact')"))
                    finally:
                        new_db_eng.dispose()

                    late_drop = await drop_tenant_database(platform_db_url, tenant_id=id_old, tenant_code=code_rebuild)
                    assert late_drop.deleted is False
                    assert late_drop.outcome is DropTenantDatabaseOutcome.IDENTITY_MISMATCH

                    verify_new = create_engine(make_url(platform_db_url).set(database=db_rebuild), poolclass=NullPool)
                    try:
                        with verify_new.connect() as conn:
                            assert conn.execute(text("SELECT v FROM precious_data")).scalar_one() == "new_owner_intact"
                    finally:
                        verify_new.dispose()

                    # 3c. 模拟预检与实际 DDL 建连之间同名库身份标记被切换 -> 实际物理连接核对阶段拒绝执行 DDL
                    await create_tenant_database(platform_db_url, tenant_id=id_swap_owner, tenant_code=code_swap)
                    async with factory() as sess:
                        await _seed_tenant(
                            sess,
                            tenant_id=id_swap_owner,
                            code=code_swap,
                            lifecycle_status=TenantLifecycleStatus.READY,
                        )
                    await migrate_tenant(id_swap_owner, platform_engine=platform_engine)

                    import app.tenancy.migrator as migrator_mod

                    original_dispose = migrator_mod.dispose_tenant_engine
                    swapped = False

                    async def _tamper_between_precheck_and_ddl(
                        tid: UUID,
                        *,
                        engine_pool: TenantEnginePool | None = None,
                    ) -> bool:
                        nonlocal swapped
                        res = await original_dispose(tid, engine_pool=engine_pool)
                        if tid == id_swap_owner and not swapped:
                            swapped = True
                            tamper_eng = create_engine(
                                platform_admin_url, isolation_level="AUTOCOMMIT", poolclass=NullPool
                            )
                            try:
                                with tamper_eng.connect() as conn:
                                    marker = tenant_identity_marker(id_swap_stranger)
                                    conn.execute(text(f"COMMENT ON DATABASE \"{db_swap}\" IS '{marker}'"))
                            finally:
                                tamper_eng.dispose()
                        return res

                    monkeypatch.setattr(migrator_mod, "dispose_tenant_engine", _tamper_between_precheck_and_ddl)
                    swap_res = await migrate_tenant(
                        id_swap_owner,
                        platform_engine=platform_engine,
                        alembic_config=extra_cfg,
                    )
                    assert swapped is True
                    assert swap_res.outcome is TenantMigrationOutcome.FAILED
                    assert swap_res.lifecycle_status is TenantLifecycleStatus.MAINTENANCE
                    assert swap_res.error_message is not None
                    assert "租户库身份核对失败" in swap_res.error_message

                    # 确认 DDL 绝未在被替换后的库上执行
                    swap_check = create_engine(make_url(platform_db_url).set(database=db_swap), poolclass=NullPool)
                    try:
                        with swap_check.connect() as conn:
                            assert (
                                conn.execute(text("SELECT to_regclass('should_not_exist_on_swap')")).scalar_one()
                                is None
                            )
                    finally:
                        swap_check.dispose()
                finally:
                    await dispose_all_tenant_engines()
                    await platform_engine.dispose()

            _run_async(_scenario())
        finally:
            for db_name in all_dbs:
                _force_drop_database_if_exists(platform_admin_url, db_name)

    _assert_databases_absent(platform_admin_url, all_dbs)


def test_regression_4_row_lock_prevents_overwriting_concurrent_disable(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """【复核项 4】成功/失败回写均用 SELECT ... FOR UPDATE，并发提交停用时绝不覆盖 disabled 或写虚假恢复审计。"""
    global _ROW_LOCK_ENTERED, _ROW_LOCK_RELEASE

    code_suc = _random_code("rlk_ok")
    code_fai = _random_code("rlk_fl")
    id_suc = uuid4()
    id_fai = uuid4()
    db_suc = tenant_database_name(code_suc)
    db_fai = tenant_database_name(code_fai)

    slow_suc_cfg, slow_suc_head = _build_test_alembic_config_with_extra_revision(
        tmp_path,
        revision_id="9900aabbcc41",
        upgrade_body=(
            "    import tests.db.test_tenancy_database_and_migrator as mod\n"
            "    assert mod._ROW_LOCK_ENTERED is not None and mod._ROW_LOCK_RELEASE is not None\n"
            "    mod._ROW_LOCK_ENTERED.set()\n"
            "    assert mod._ROW_LOCK_RELEASE.wait(timeout=15)\n"
            '    op.create_table("test_rlk_ok", sa.Column("id", sa.Integer(), primary_key=True))'
        ),
    )
    slow_fai_cfg, _ = _build_test_alembic_config_with_extra_revision(
        tmp_path,
        revision_id="9900aabbcc42",
        upgrade_body=(
            "    import tests.db.test_tenancy_database_and_migrator as mod\n"
            "    assert mod._ROW_LOCK_ENTERED is not None and mod._ROW_LOCK_RELEASE is not None\n"
            "    mod._ROW_LOCK_ENTERED.set()\n"
            "    assert mod._ROW_LOCK_RELEASE.wait(timeout=15)\n"
            '    op.create_table("test_rlk_conflict", sa.Column("id", sa.Integer(), primary_key=True))'
        ),
    )

    with temporary_platform_database(platform_admin_url) as (platform_db_name, platform_db_url):
        try:

            async def _scenario() -> None:
                global _ROW_LOCK_ENTERED, _ROW_LOCK_RELEASE
                platform_engine = create_platform_engine(platform_db_url)
                factory = create_platform_session_factory(platform_engine)
                try:
                    await create_tenant_database(platform_db_url, tenant_id=id_suc, tenant_code=code_suc)
                    await create_tenant_database(platform_db_url, tenant_id=id_fai, tenant_code=code_fai)
                    async with factory() as sess:
                        await _seed_tenant(
                            sess,
                            tenant_id=id_suc,
                            code=code_suc,
                            lifecycle_status=TenantLifecycleStatus.MAINTENANCE,
                            migration_status=TenantMigrationStatus.FAILED,
                        )
                        await _seed_tenant(
                            sess,
                            tenant_id=id_fai,
                            code=code_fai,
                            lifecycle_status=TenantLifecycleStatus.READY,
                        )
                    await migrate_tenant(id_fai, platform_engine=platform_engine)

                    # 4a. 真实交错：独立停用事务先锁行改 disabled 暂不提交，放行 DDL 并观测阻塞等行锁后再提交停用
                    entered_1 = threading.Event()
                    release_1 = threading.Event()
                    _ROW_LOCK_ENTERED = entered_1
                    _ROW_LOCK_RELEASE = release_1

                    task_suc = asyncio.create_task(
                        migrate_tenant(id_suc, platform_engine=platform_engine, alembic_config=slow_suc_cfg)
                    )
                    assert await asyncio.to_thread(entered_1.wait, 15.0)

                    async with factory() as disable_sess:
                        blocker_pid_1 = int((await disable_sess.execute(text("SELECT pg_backend_pid()"))).scalar_one())
                        locked = (
                            await disable_sess.execute(select(Tenant).where(Tenant.id == id_suc).with_for_update())
                        ).scalar_one()
                        locked.lifecycle_status = TenantLifecycleStatus.DISABLED
                        await disable_sess.flush()

                        # 未提交停用事务前即放行 DDL，确认迁移最终写回真实阻塞在行锁上
                        release_1.set()
                        await async_wait_for_lock_waiters(
                            platform_admin_url,
                            blocker_pid=blocker_pid_1,
                            db_name=platform_db_name,
                        )
                        assert not task_suc.done()

                        await disable_sess.commit()

                    res_suc = await task_suc
                    assert res_suc.outcome is TenantMigrationOutcome.SUCCEEDED
                    assert res_suc.schema_revision == slow_suc_head
                    assert res_suc.lifecycle_status is TenantLifecycleStatus.DISABLED
                    assert res_suc.recovered_from_maintenance is False

                    async with factory() as verify_sess:
                        row_suc = await verify_sess.get(Tenant, id_suc, populate_existing=True)
                        assert row_suc is not None
                        assert row_suc.lifecycle_status is TenantLifecycleStatus.DISABLED
                        assert row_suc.migration_status is TenantMigrationStatus.COMPLETED
                        rec_audits = (
                            (
                                await verify_sess.execute(
                                    select(PlatformAuditLog).where(
                                        PlatformAuditLog.action == AuditAction.TENANT_MIGRATION_RECOVERED.value
                                    )
                                )
                            )
                            .scalars()
                            .all()
                        )
                        assert rec_audits == []

                    # 4b. 真实交错（失败路径）：停用事务先锁行暂不提交，放行 DDL 失败并观测阻塞等行锁后再提交停用
                    fai_eng = create_engine(make_url(platform_db_url).set(database=db_fai), poolclass=NullPool)
                    try:
                        with fai_eng.begin() as conn:
                            conn.execute(text("CREATE TABLE test_rlk_conflict (id INT PRIMARY KEY)"))
                    finally:
                        fai_eng.dispose()

                    entered_2 = threading.Event()
                    release_2 = threading.Event()
                    _ROW_LOCK_ENTERED = entered_2
                    _ROW_LOCK_RELEASE = release_2

                    task_fai = asyncio.create_task(
                        migrate_tenant(id_fai, platform_engine=platform_engine, alembic_config=slow_fai_cfg)
                    )
                    assert await asyncio.to_thread(entered_2.wait, 15.0)

                    async with factory() as disable_sess:
                        blocker_pid_2 = int((await disable_sess.execute(text("SELECT pg_backend_pid()"))).scalar_one())
                        locked = (
                            await disable_sess.execute(select(Tenant).where(Tenant.id == id_fai).with_for_update())
                        ).scalar_one()
                        locked.lifecycle_status = TenantLifecycleStatus.DISABLED
                        await disable_sess.flush()

                        release_2.set()
                        await async_wait_for_lock_waiters(
                            platform_admin_url,
                            blocker_pid=blocker_pid_2,
                            db_name=platform_db_name,
                        )
                        assert not task_fai.done()

                        await disable_sess.commit()

                    res_fai = await task_fai
                    assert res_fai.outcome is TenantMigrationOutcome.FAILED
                    assert res_fai.lifecycle_status is TenantLifecycleStatus.DISABLED
                    assert res_fai.migration_status is TenantMigrationStatus.FAILED

                    async with factory() as verify_sess:
                        row_fai = await verify_sess.get(Tenant, id_fai, populate_existing=True)
                        assert row_fai is not None
                        assert row_fai.lifecycle_status is TenantLifecycleStatus.DISABLED
                        assert row_fai.migration_status is TenantMigrationStatus.FAILED
                        fail_audit = (
                            await verify_sess.execute(
                                select(PlatformAuditLog).where(
                                    PlatformAuditLog.action == AuditAction.TENANT_MIGRATION_FAILED.value,
                                    PlatformAuditLog.target_id == str(id_fai),
                                )
                            )
                        ).scalar_one()
                        assert fail_audit.detail["from_lifecycle_status"] == "disabled"
                        assert fail_audit.detail["to_lifecycle_status"] == "disabled"
                finally:
                    if _ROW_LOCK_RELEASE is not None:
                        _ROW_LOCK_RELEASE.set()
                    _ROW_LOCK_ENTERED = None
                    _ROW_LOCK_RELEASE = None
                    await dispose_all_tenant_engines()
                    await platform_engine.dispose()

            _run_async(_scenario())
        finally:
            _run_async(drop_tenant_database(platform_db_url, tenant_id=id_suc, tenant_code=code_suc))
            _run_async(drop_tenant_database(platform_db_url, tenant_id=id_fai, tenant_code=code_fai))

    _assert_databases_absent(platform_admin_url, [db_suc, db_fai])


def test_regression_5_zero_raw_exception_text_or_dsn_leak_across_all_channels(
    platform_admin_url: str,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """【复核项 5】零转发原始异常正文：覆盖无口令关键字 DSN、跨行带引号凭据及含敏感字段值的 PG 报错。"""
    # 1. 受控错误映射单元测试：覆盖无口令 libpq DSN、跨行带引号凭据及字段哨兵值
    dsn_no_pwd = RuntimeError("connection failed: host=10.20.30.40 port=5432 dbname=prod_plat user=ops_admin")
    dsn_quoted = RuntimeError("host=db.secret.internal user='ops' password='line1\nTOP_SECRET_CRED_99'")
    for exc_sample in (dsn_no_pwd, dsn_quoted):
        msg = format_safe_database_error(exc_sample, prefix="租户库迁移失败")
        for sentinel in (
            "10.20.30.40",
            "prod_plat",
            "ops_admin",
            "host=",
            "port=",
            "dbname=",
            "user=",
            "db.secret.internal",
            "TOP_SECRET_CRED_99",
        ):
            assert sentinel not in msg
        assert "未预期的内部异常" in msg

    # 2. 真实 PostgreSQL 18 迁移分别触发：
    #    (a) 含敏感哨兵值的 PG 数据转换报错（SQLSTATE 22P02）
    #    (b) 含无口令关键字 DSN 与跨行带引号凭据的原始异常
    sentinel_value = "SENSITIVE_ID_CARD_110101199001019999"
    dsn_sentinel_host = "10.20.30.40"
    dsn_sentinel_cred = "TOP_SECRET_CRED_99"
    code = _random_code("red_t")
    tenant_id = uuid4()
    db_name = tenant_database_name(code)

    bad_data_cfg, _ = _build_test_alembic_config_with_extra_revision(
        tmp_path,
        revision_id="9900aabbcc51",
        upgrade_body=f"    op.execute(sa.text(\"SELECT '{sentinel_value}'::integer\"))",
    )
    bad_dsn_cfg, _ = _build_test_alembic_config_with_extra_revision(
        tmp_path,
        revision_id="9900aabbcc52",
        upgrade_body=(
            f'    raise RuntimeError("host={dsn_sentinel_host} port=5432 dbname=prod_plat user=ops_admin '
            f"password='line1\\n{dsn_sentinel_cred}'\")"
        ),
    )

    with temporary_platform_database(platform_admin_url) as (_platform_db, platform_db_url):
        settings = _make_settings(platform_db_url)
        forbidden = [
            *_collect_forbidden_url_fragments(platform_db_url),
            sentinel_value,
            dsn_sentinel_host,
            dsn_sentinel_cred,
            "prod_plat",
            "ops_admin",
            "host=",
            "port=",
            "dbname=",
        ]
        try:

            async def _prep() -> None:
                platform_engine = create_platform_engine(platform_db_url)
                factory = create_platform_session_factory(platform_engine)
                try:
                    await create_tenant_database(platform_db_url, tenant_id=tenant_id, tenant_code=code)
                    async with factory() as sess:
                        await _seed_tenant(
                            sess, tenant_id=tenant_id, code=code, lifecycle_status=TenantLifecycleStatus.READY
                        )
                    await migrate_tenant(tenant_id, platform_engine=platform_engine)
                finally:
                    await dispose_all_tenant_engines()
                    await platform_engine.dispose()

            _run_async(_prep())

            # 分别验证批量 CLI 与单租户 CLI 输出流、日志、租户表、审计表全通道零泄露
            with caplog.at_level(logging.DEBUG):
                out_batch, err_batch = io.StringIO(), io.StringIO()
                rc_batch = cli_main(
                    ["tenants", "migrate"],
                    settings=settings,
                    alembic_config=bad_data_cfg,
                    stdout=out_batch,
                    stderr=err_batch,
                )
                out_single, err_single = io.StringIO(), io.StringIO()
                rc_single = cli_main(
                    ["tenants", "migrate", "--tenant", code],
                    settings=settings,
                    alembic_config=bad_dsn_cfg,
                    stdout=out_single,
                    stderr=err_single,
                )

            assert rc_batch == 1
            assert rc_single == 1
            for stream_text in (
                out_batch.getvalue(),
                err_batch.getvalue(),
                out_single.getvalue(),
                err_single.getvalue(),
                caplog.text,
            ):
                _assert_no_secrets_in_text(stream_text, forbidden)
                assert "user=" not in stream_text

            assert "SQLSTATE 22P02" in out_batch.getvalue()
            assert "数据类型或输入格式无效" in out_batch.getvalue()
            assert "未预期的内部异常" in out_single.getvalue()

            async def _verify_db_and_audits() -> None:
                platform_engine = create_platform_engine(platform_db_url)
                factory = create_platform_session_factory(platform_engine)
                try:
                    async with factory() as sess:
                        row = await sess.get(Tenant, tenant_id, populate_existing=True)
                        assert row is not None
                        assert row.migration_error is not None
                        assert "未预期的内部异常" in row.migration_error
                        _assert_no_secrets_in_text(row.migration_error, forbidden)
                        assert "user=" not in row.migration_error

                        audits = (
                            (await sess.execute(select(PlatformAuditLog).order_by(PlatformAuditLog.occurred_at)))
                            .scalars()
                            .all()
                        )
                        assert len(audits) == 2
                        assert "SQLSTATE 22P02" in str(audits[0].detail["error_summary"])
                        assert "未预期的内部异常" in str(audits[1].detail["error_summary"])
                        for audit in audits:
                            assert "user=" not in str(audit.detail["error_summary"])
                            serialized = json.dumps(
                                {
                                    "actor_description": audit.actor_description,
                                    "reason": audit.reason,
                                    "detail": audit.detail,
                                },
                                ensure_ascii=False,
                            )
                            _assert_no_secrets_in_text(serialized, forbidden)
                finally:
                    await platform_engine.dispose()

            _run_async(_verify_db_and_audits())
        finally:
            _run_async(drop_tenant_database(platform_db_url, tenant_id=tenant_id, tenant_code=code))

    _assert_databases_absent(platform_admin_url, [db_name])


def test_regression_6_unmarked_db_with_foreign_table_in_custom_schema_rejected(
    platform_admin_url: str,
) -> None:
    """【复核项 6】非 public schema 中仅有外部表（FOREIGN TABLE）的无标记库必须被拒绝认领且原对象完好。"""
    code = _random_code("ftbl_t")
    tenant_id = uuid4()
    db_name = tenant_database_name(code)

    with temporary_platform_database(platform_admin_url) as (_platform_db, platform_db_url):
        try:
            admin_eng = create_engine(platform_admin_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
            try:
                with admin_eng.connect() as conn:
                    conn.execute(text(f'CREATE DATABASE "{db_name}"'))
            finally:
                admin_eng.dispose()

            target_eng = create_engine(make_url(platform_db_url).set(database=db_name), poolclass=NullPool)
            try:
                with target_eng.begin() as conn:
                    conn.execute(text("CREATE SCHEMA ext_ns"))
                    conn.execute(text("CREATE FOREIGN DATA WRAPPER dummy_fdw"))
                    conn.execute(text("CREATE SERVER dummy_srv FOREIGN DATA WRAPPER dummy_fdw"))
                    conn.execute(text("CREATE FOREIGN TABLE ext_ns.remote_items (id INT) SERVER dummy_srv"))
            finally:
                target_eng.dispose()

            with pytest.raises(TenantDatabaseConflictError, match=r"^数据库已存在且不属于该租户$"):
                _run_async(create_tenant_database(platform_db_url, tenant_id=tenant_id, tenant_code=code))

            # 核查原库注释仍为空且外部表定义完好
            check_admin = create_engine(platform_admin_url, poolclass=NullPool)
            try:
                with check_admin.connect() as conn:
                    comment = conn.execute(
                        text(
                            "SELECT pg_catalog.shobj_description(oid, 'pg_database') "
                            "FROM pg_catalog.pg_database WHERE datname = :db"
                        ),
                        {"db": db_name},
                    ).scalar_one()
                    assert comment is None
            finally:
                check_admin.dispose()

            check_ftbl = create_engine(make_url(platform_db_url).set(database=db_name), poolclass=NullPool)
            try:
                with check_ftbl.connect() as conn:
                    relkind = conn.execute(
                        text(
                            "SELECT c.relkind FROM pg_catalog.pg_class AS c "
                            "JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace "
                            "WHERE n.nspname = 'ext_ns' AND c.relname = 'remote_items'"
                        )
                    ).scalar_one()
                    assert relkind == "f"
            finally:
                check_ftbl.dispose()
        finally:
            _force_drop_database_if_exists(platform_admin_url, db_name)

    _assert_databases_absent(platform_admin_url, [db_name])


def test_regression_7_batch_migration_isolates_single_tenant_lock_timeout(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """【复核项 7】批量迁移时第一租户平台行锁超时（lock_timeout）不中断后续租户，汇总如实报错且退出码非 0。"""
    base_head = get_tenant_schema_head()
    code_1 = _random_code("a_lkt")
    code_2 = _random_code("b_ok2")
    id_1 = uuid4()
    id_2 = uuid4()
    db_1 = tenant_database_name(code_1)
    db_2 = tenant_database_name(code_2)

    extra_cfg, extra_head = _build_test_alembic_config_with_extra_revision(
        tmp_path,
        revision_id="9900aabbcc71",
        upgrade_body='    op.create_table("test_batch_iso_ok", sa.Column("id", sa.Integer(), primary_key=True))',
    )

    with temporary_platform_database(platform_admin_url) as (platform_db_name, platform_db_url):
        settings = _make_settings(platform_db_url)
        forbidden = _collect_forbidden_url_fragments(platform_db_url)
        try:

            async def _setup() -> None:
                platform_engine = create_platform_engine(platform_db_url)
                factory = create_platform_session_factory(platform_engine)
                try:
                    await create_tenant_database(platform_db_url, tenant_id=id_1, tenant_code=code_1)
                    await create_tenant_database(platform_db_url, tenant_id=id_2, tenant_code=code_2)
                    async with factory() as sess:
                        await _seed_tenant(
                            sess, tenant_id=id_1, code=code_1, lifecycle_status=TenantLifecycleStatus.READY
                        )
                        await _seed_tenant(
                            sess, tenant_id=id_2, code=code_2, lifecycle_status=TenantLifecycleStatus.READY
                        )
                    await migrate_tenant(id_1, platform_engine=platform_engine)
                    await migrate_tenant(id_2, platform_engine=platform_engine)
                finally:
                    await dispose_all_tenant_engines()
                    await platform_engine.dispose()

            _run_async(_setup())

            # 为本临时平台库配置有限 lock_timeout（仅作用于该临时平台库的新会话）
            admin_eng = create_engine(platform_admin_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
            try:
                with admin_eng.connect() as conn:
                    conn.execute(text(f"ALTER DATABASE \"{platform_db_name}\" SET lock_timeout = '150ms'"))
            finally:
                admin_eng.dispose()

            # 独立事务长期锁住第一租户的平台行，使第一租户行锁等待超时
            holder_eng = create_engine(platform_db_url, poolclass=NullPool)
            try:
                with holder_eng.begin() as holder_conn:
                    holder_conn.execute(
                        text("SELECT id FROM tenants WHERE id = :tid FOR UPDATE"),
                        {"tid": id_1},
                    )
                    out_buf, err_buf = io.StringIO(), io.StringIO()
                    exit_code = cli_main(
                        ["tenants", "migrate"],
                        settings=settings,
                        alembic_config=extra_cfg,
                        stdout=out_buf,
                        stderr=err_buf,
                    )
            finally:
                holder_eng.dispose()

            cli_out = out_buf.getvalue()
            cli_err = err_buf.getvalue()
            assert exit_code != 0
            assert cli_err == ""
            assert "总计：2，执行：2，成功：1，失败：1，跳过：0" in cli_out
            assert f"[失败] {code_1}" in cli_out
            assert "SQLSTATE 55P03" in cli_out
            assert "平台库状态未更新" in cli_out
            assert f"[成功] {code_2}" in cli_out
            _assert_no_secrets_in_text(cli_out, forbidden)

            # 校验第二租户确实升级到新 head，第一租户未被虚假标为已完成
            async def _verify() -> None:
                platform_engine = create_platform_engine(platform_db_url)
                factory = create_platform_session_factory(platform_engine)
                try:
                    async with factory() as sess:
                        t_1 = await sess.get(Tenant, id_1, populate_existing=True)
                        t_2 = await sess.get(Tenant, id_2, populate_existing=True)
                        assert t_1 is not None
                        assert t_2 is not None
                        assert t_1.schema_revision == base_head
                        assert t_2.schema_revision == extra_head
                        assert t_2.migration_status is TenantMigrationStatus.COMPLETED
                        assert t_2.lifecycle_status is TenantLifecycleStatus.READY
                finally:
                    await platform_engine.dispose()

            _run_async(_verify())
        finally:
            _run_async(drop_tenant_database(platform_db_url, tenant_id=id_1, tenant_code=code_1))
            _run_async(drop_tenant_database(platform_db_url, tenant_id=id_2, tenant_code=code_2))

    _assert_databases_absent(platform_admin_url, [db_1, db_2])


def test_regression_r2_1_schema_like_pgxtoast_and_pgxtemp_not_excluded(
    platform_admin_url: str,
) -> None:
    """【回归｜项 6 增量】合法 schema pgxtoast_archive / pgxtemp1archive 含普通/分区/外部表不得被误排除。"""
    code_toast = _random_code("px_tst")
    code_temp = _random_code("px_tmp")
    code_ftbl = _random_code("px_ftb")
    db_toast = tenant_database_name(code_toast)
    db_temp = tenant_database_name(code_temp)
    db_ftbl = tenant_database_name(code_ftbl)
    all_dbs = [db_toast, db_temp, db_ftbl]
    tenant_id = uuid4()

    with temporary_platform_database(platform_admin_url) as (_platform_db, platform_db_url):
        try:
            admin_eng = create_engine(platform_admin_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
            try:
                with admin_eng.connect() as conn:
                    for db_name in all_dbs:
                        conn.execute(text(f'CREATE DATABASE "{db_name}"'))
            finally:
                admin_eng.dispose()

            # 1) pgxtoast_archive 中普通表
            eng_toast = create_engine(make_url(platform_db_url).set(database=db_toast), poolclass=NullPool)
            try:
                with eng_toast.begin() as conn:
                    conn.execute(text("CREATE SCHEMA pgxtoast_archive"))
                    conn.execute(text("CREATE TABLE pgxtoast_archive.records (id INT PRIMARY KEY, v TEXT NOT NULL)"))
                    conn.execute(text("INSERT INTO pgxtoast_archive.records (id, v) VALUES (1, 'keep_toast')"))
            finally:
                eng_toast.dispose()

            # 2) pgxtemp1archive 中分区表
            eng_temp = create_engine(make_url(platform_db_url).set(database=db_temp), poolclass=NullPool)
            try:
                with eng_temp.begin() as conn:
                    conn.execute(text("CREATE SCHEMA pgxtemp1archive"))
                    conn.execute(
                        text(
                            "CREATE TABLE pgxtemp1archive.part_events (id INT NOT NULL, v TEXT) PARTITION BY RANGE (id)"
                        )
                    )
                    conn.execute(
                        text(
                            "CREATE TABLE pgxtemp1archive.part_events_p1 PARTITION OF pgxtemp1archive.part_events "
                            "FOR VALUES FROM (0) TO (100)"
                        )
                    )
                    conn.execute(text("INSERT INTO pgxtemp1archive.part_events (id, v) VALUES (7, 'keep_temp')"))
            finally:
                eng_temp.dispose()

            # 3) pgxtoast_archive 中外部表
            eng_ftbl = create_engine(make_url(platform_db_url).set(database=db_ftbl), poolclass=NullPool)
            try:
                with eng_ftbl.begin() as conn:
                    conn.execute(text("CREATE SCHEMA pgxtoast_archive"))
                    conn.execute(text("CREATE FOREIGN DATA WRAPPER dummy_fdw_r2"))
                    conn.execute(text("CREATE SERVER dummy_srv_r2 FOREIGN DATA WRAPPER dummy_fdw_r2"))
                    conn.execute(text("CREATE FOREIGN TABLE pgxtoast_archive.ext_items (id INT) SERVER dummy_srv_r2"))
            finally:
                eng_ftbl.dispose()

            # 全部 3 个库均必须被建库原语拒绝、注释保持 None、删库原语拒绝、原表数据保留
            for code, db_name in ((code_toast, db_toast), (code_temp, db_temp), (code_ftbl, db_ftbl)):
                with pytest.raises(TenantDatabaseConflictError, match=r"^数据库已存在且不属于该租户$"):
                    _run_async(create_tenant_database(platform_db_url, tenant_id=tenant_id, tenant_code=code))

                drop_res = _run_async(drop_tenant_database(platform_db_url, tenant_id=tenant_id, tenant_code=code))
                assert drop_res.deleted is False
                assert drop_res.outcome is DropTenantDatabaseOutcome.IDENTITY_MISMATCH

                check_admin = create_engine(platform_admin_url, poolclass=NullPool)
                try:
                    with check_admin.connect() as conn:
                        comment = conn.execute(
                            text(
                                "SELECT pg_catalog.shobj_description(oid, 'pg_database') "
                                "FROM pg_catalog.pg_database WHERE datname = :db"
                            ),
                            {"db": db_name},
                        ).scalar_one()
                        assert comment is None
                finally:
                    check_admin.dispose()

            verify_toast = create_engine(make_url(platform_db_url).set(database=db_toast), poolclass=NullPool)
            try:
                with verify_toast.connect() as conn:
                    assert conn.execute(text("SELECT v FROM pgxtoast_archive.records WHERE id = 1")).scalar_one() == (
                        "keep_toast"
                    )
            finally:
                verify_toast.dispose()

            verify_temp = create_engine(make_url(platform_db_url).set(database=db_temp), poolclass=NullPool)
            try:
                with verify_temp.connect() as conn:
                    assert conn.execute(
                        text("SELECT v FROM pgxtemp1archive.part_events WHERE id = 7")
                    ).scalar_one() == ("keep_temp")
            finally:
                verify_temp.dispose()
        finally:
            for db_name in all_dbs:
                _force_drop_database_if_exists(platform_admin_url, db_name)

    _assert_databases_absent(platform_admin_url, all_dbs)


def test_regression_r2_2_cancel_during_writeback_wait_and_release_stage(
    platform_admin_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """【第 2 轮｜项 2 收口】最终写回等待行锁期间取消（成败双路径）、释放阶段取消传播及子任务自取消不死等。"""
    import app.tenancy.migrator as migrator_mod

    # 子测试 A：内部子任务自身被取消时，await_completion 必须立即传播，绝不死等
    async def _self_cancelled_subtask() -> None:
        raise asyncio.CancelledError

    async def _check_subtask_cancel() -> None:
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(await_completion(_self_cancelled_subtask()), timeout=2.0)

    _run_async(_check_subtask_cancel())

    # 子测试 B：成功写回等行锁期间取消 + 失败写回等行锁期间取消 + 仅在释放阶段收到取消
    code_suc = _random_code("cwb_ok")
    code_fai = _random_code("cwb_fl")
    code_rel = _random_code("crl_ok")
    id_suc = uuid4()
    id_fai = uuid4()
    id_rel = uuid4()
    db_suc = tenant_database_name(code_suc)
    db_fai = tenant_database_name(code_fai)
    db_rel = tenant_database_name(code_rel)
    all_dbs = [db_suc, db_fai, db_rel]

    cfg_suc, head_suc = _build_test_alembic_config_with_extra_revision(
        tmp_path,
        revision_id="9900aabbcc81",
        upgrade_body='    op.create_table("test_cwb_ok", sa.Column("id", sa.Integer(), primary_key=True))',
    )
    cfg_fai, _ = _build_test_alembic_config_with_extra_revision(
        tmp_path,
        revision_id="9900aabbcc82",
        upgrade_body='    op.create_table("test_cwb_conflict", sa.Column("id", sa.Integer(), primary_key=True))',
    )
    cfg_rel, head_rel = _build_test_alembic_config_with_extra_revision(
        tmp_path,
        revision_id="9900aabbcc83",
        upgrade_body='    op.create_table("test_crl_ok", sa.Column("id", sa.Integer(), primary_key=True))',
    )

    with temporary_platform_database(platform_admin_url) as (platform_db_name, platform_db_url):
        try:

            async def _scenario() -> None:
                platform_engine = create_platform_engine(platform_db_url)
                factory = create_platform_session_factory(platform_engine)
                try:
                    for tid, code, lc in (
                        (id_suc, code_suc, TenantLifecycleStatus.MAINTENANCE),
                        (id_fai, code_fai, TenantLifecycleStatus.READY),
                        (id_rel, code_rel, TenantLifecycleStatus.READY),
                    ):
                        await create_tenant_database(platform_db_url, tenant_id=tid, tenant_code=code)
                        async with factory() as sess:
                            await _seed_tenant(sess, tenant_id=tid, code=code, lifecycle_status=lc)
                        if tid != id_suc:
                            await migrate_tenant(tid, platform_engine=platform_engine)

                    # 预置冲突表给 id_fai
                    fai_eng = create_engine(make_url(platform_db_url).set(database=db_fai), poolclass=NullPool)
                    try:
                        with fai_eng.begin() as conn:
                            conn.execute(text("CREATE TABLE test_cwb_conflict (id INT PRIMARY KEY)"))
                    finally:
                        fai_eng.dispose()

                    # B1：成功路径 —— DDL 结束后进入最终写回等待行锁期间取消调用者
                    # 使用受控钩子：在 DDL 结束后、首次进入最终写回前先锁住该租户行
                    orig_lock_row = migrator_mod._lock_tenant_row
                    row_lock_calls: dict[UUID, int] = {}
                    holder_ready = asyncio.Event()
                    holder_release = asyncio.Event()
                    holder_pid: int | None = None

                    async def _hold_row_for(tid: UUID) -> None:
                        nonlocal holder_pid
                        async with factory() as hold_sess:
                            holder_pid = int((await hold_sess.execute(text("SELECT pg_backend_pid()"))).scalar_one())
                            await hold_sess.execute(select(Tenant.id).where(Tenant.id == tid).with_for_update())
                            holder_ready.set()
                            await holder_release.wait()
                            await hold_sess.commit()

                    async def _intercept_second_lock_row(session: AsyncSession, tid: UUID) -> Tenant:
                        row_lock_calls[tid] = row_lock_calls.get(tid, 0) + 1
                        if tid in (id_suc, id_fai) and row_lock_calls[tid] == 2:
                            await holder_ready.wait()
                        return await orig_lock_row(session, tid)

                    monkeypatch.setattr(migrator_mod, "_lock_tenant_row", _intercept_second_lock_row)

                    # --- 成功写回取消 ---
                    holder_task_1 = asyncio.create_task(_hold_row_for(id_suc))
                    # 等首次 migrating 提交后由 holder 获取行锁，这里先让 holder 等 migrating 提交
                    # 更稳妥：在 dispose_tenant_engine（DDL 前）触发启动 holder
                    holder_task_1.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await holder_task_1
                    holder_ready.clear()
                    holder_release.clear()

                    orig_dispose = migrator_mod.dispose_tenant_engine
                    active_holder_tasks: list[asyncio.Task[None]] = []
                    triggered_holders: set[UUID] = set()

                    async def _start_holder_after_migrating(
                        tid: UUID,
                        *,
                        engine_pool: TenantEnginePool | None = None,
                    ) -> bool:
                        if tid in (id_suc, id_fai) and tid not in triggered_holders:
                            triggered_holders.add(tid)
                            active_holder_tasks.append(asyncio.create_task(_hold_row_for(tid)))
                        return await orig_dispose(tid, engine_pool=engine_pool)

                    monkeypatch.setattr(migrator_mod, "dispose_tenant_engine", _start_holder_after_migrating)

                    lock_key_suc = tenant_migration_lock_key(id_suc)
                    task_suc = asyncio.create_task(
                        migrate_tenant(id_suc, platform_engine=platform_engine, alembic_config=cfg_suc)
                    )
                    await asyncio.wait_for(holder_ready.wait(), timeout=10.0)
                    assert holder_pid is not None
                    await asyncio.to_thread(
                        wait_for_lock_waiters,
                        platform_admin_url,
                        blocker_pid=holder_pid,
                        db_name=platform_db_name,
                    )

                    # 迁移已结束 DDL 正在等待最终成功写回的行锁：此时取消调用者
                    task_suc.cancel()
                    await asyncio.sleep(0.1)
                    assert not task_suc.done()
                    assert _count_advisory_lock_sync(platform_db_url, lock_key_suc) == 1

                    # 释放行锁 -> 写回完成并提交后才释放咨询锁并传播 CancelledError
                    holder_release.set()
                    await active_holder_tasks.pop()
                    with pytest.raises(asyncio.CancelledError):
                        await task_suc

                    assert _count_advisory_lock_sync(platform_db_url, lock_key_suc) == 0
                    async with factory() as sess:
                        row_suc = await sess.get(Tenant, id_suc, populate_existing=True)
                        assert row_suc is not None
                        assert row_suc.schema_revision == head_suc
                        assert row_suc.migration_status is TenantMigrationStatus.COMPLETED
                        assert row_suc.lifecycle_status is TenantLifecycleStatus.READY
                        rec_audit = (
                            await sess.execute(
                                select(PlatformAuditLog).where(
                                    PlatformAuditLog.action == AuditAction.TENANT_MIGRATION_RECOVERED.value,
                                    PlatformAuditLog.target_id == str(id_suc),
                                )
                            )
                        ).scalar_one_or_none()
                        assert rec_audit is not None

                    # --- 失败写回取消 ---
                    holder_ready.clear()
                    holder_release.clear()
                    lock_key_fai = tenant_migration_lock_key(id_fai)
                    task_fai = asyncio.create_task(
                        migrate_tenant(id_fai, platform_engine=platform_engine, alembic_config=cfg_fai)
                    )
                    await asyncio.wait_for(holder_ready.wait(), timeout=10.0)
                    assert holder_pid is not None
                    await asyncio.to_thread(
                        wait_for_lock_waiters,
                        platform_admin_url,
                        blocker_pid=holder_pid,
                        db_name=platform_db_name,
                    )

                    task_fai.cancel()
                    await asyncio.sleep(0.1)
                    assert not task_fai.done()
                    assert _count_advisory_lock_sync(platform_db_url, lock_key_fai) == 1

                    holder_release.set()
                    await active_holder_tasks.pop()
                    with pytest.raises(asyncio.CancelledError):
                        await task_fai

                    assert _count_advisory_lock_sync(platform_db_url, lock_key_fai) == 0
                    async with factory() as sess:
                        row_fai = await sess.get(Tenant, id_fai, populate_existing=True)
                        assert row_fai is not None
                        assert row_fai.migration_status is TenantMigrationStatus.FAILED
                        assert row_fai.lifecycle_status is TenantLifecycleStatus.MAINTENANCE
                        fail_audit = (
                            await sess.execute(
                                select(PlatformAuditLog).where(
                                    PlatformAuditLog.action == AuditAction.TENANT_MIGRATION_FAILED.value,
                                    PlatformAuditLog.target_id == str(id_fai),
                                )
                            )
                        ).scalar_one_or_none()
                        assert fail_audit is not None

                    # B2：仅在释放咨询锁阶段收到外部取消 -> 释放必须完成且 CancelledError 必须向上传播
                    monkeypatch.setattr(migrator_mod, "_lock_tenant_row", orig_lock_row)
                    monkeypatch.setattr(migrator_mod, "dispose_tenant_engine", orig_dispose)

                    orig_release = migrator_mod._release_lock_connection
                    in_release = asyncio.Event()
                    allow_release = asyncio.Event()

                    async def _slow_release(
                        lock_conn: AsyncConnection,
                        *,
                        lock_key: int | None,
                        tenant_id: UUID,
                    ) -> None:
                        if tenant_id == id_rel:
                            in_release.set()
                            await allow_release.wait()
                        await orig_release(lock_conn, lock_key=lock_key, tenant_id=tenant_id)

                    monkeypatch.setattr(migrator_mod, "_release_lock_connection", _slow_release)

                    lock_key_rel = tenant_migration_lock_key(id_rel)
                    task_rel = asyncio.create_task(
                        migrate_tenant(id_rel, platform_engine=platform_engine, alembic_config=cfg_rel)
                    )
                    await asyncio.wait_for(in_release.wait(), timeout=10.0)
                    task_rel.cancel()
                    await asyncio.sleep(0.1)
                    assert not task_rel.done()

                    allow_release.set()
                    with pytest.raises(asyncio.CancelledError):
                        await task_rel

                    assert _count_advisory_lock_sync(platform_db_url, lock_key_rel) == 0
                    async with factory() as sess:
                        row_rel = await sess.get(Tenant, id_rel, populate_existing=True)
                        assert row_rel is not None
                        assert row_rel.schema_revision == head_rel
                        assert row_rel.migration_status is TenantMigrationStatus.COMPLETED
                finally:
                    await dispose_all_tenant_engines()
                    await platform_engine.dispose()

            _run_async(_scenario())
        finally:
            for tid, code in ((id_suc, code_suc), (id_fai, code_fai), (id_rel, code_rel)):
                _run_async(drop_tenant_database(platform_db_url, tenant_id=tid, tenant_code=code))

    _assert_databases_absent(platform_admin_url, all_dbs)


def test_regression_r2_5_batch_stage_isolation_cleanup_lock_release_and_platform_unavailable(
    platform_admin_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """【第 2 轮｜项 7 收口】4 场景：成功写回后清理失败、migrating 后写回超时、已提交后锁释放失败、53300 全局中止。"""
    import psycopg.errors as pg_errors

    import app.tenancy.migrator as migrator_mod

    base_head = get_tenant_schema_head()
    code_1 = _random_code("a_st1")
    code_2 = _random_code("b_st2")
    id_1 = uuid4()
    id_2 = uuid4()
    db_1 = tenant_database_name(code_1)
    db_2 = tenant_database_name(code_2)

    cfg_1, head_1 = _build_test_alembic_config_with_extra_revision(
        tmp_path,
        revision_id="9900aabbcc91",
        upgrade_body='    op.create_table("test_st_step1", sa.Column("id", sa.Integer(), primary_key=True))',
    )
    cfg_2, head_2 = _build_test_alembic_config_with_extra_revision(
        tmp_path,
        revision_id="9900aabbcc92",
        upgrade_body='    op.create_table("test_st_step2", sa.Column("id", sa.Integer(), primary_key=True))',
    )
    cfg_3, head_3 = _build_test_alembic_config_with_extra_revision(
        tmp_path,
        revision_id="9900aabbcc93",
        upgrade_body='    op.create_table("test_st_step3", sa.Column("id", sa.Integer(), primary_key=True))',
    )

    # 场景 ①：成功写回后单租户清理缓存引擎失败 -> 保留已提交版本、无虚假失败审计、后续租户成功、CLI 非 0
    with temporary_platform_database(platform_admin_url) as (_plat_db_1, plat_url_1):
        settings_1 = _make_settings(plat_url_1)
        try:

            async def _prep_1() -> None:
                eng = create_platform_engine(plat_url_1)
                fac = create_platform_session_factory(eng)
                try:
                    await create_tenant_database(plat_url_1, tenant_id=id_1, tenant_code=code_1)
                    await create_tenant_database(plat_url_1, tenant_id=id_2, tenant_code=code_2)
                    async with fac() as sess:
                        await _seed_tenant(
                            sess, tenant_id=id_1, code=code_1, lifecycle_status=TenantLifecycleStatus.READY
                        )
                        await _seed_tenant(
                            sess, tenant_id=id_2, code=code_2, lifecycle_status=TenantLifecycleStatus.READY
                        )
                    await migrate_tenant(id_1, platform_engine=eng)
                    await migrate_tenant(id_2, platform_engine=eng)
                finally:
                    await dispose_all_tenant_engines()
                    await eng.dispose()

            _run_async(_prep_1())

            orig_dispose = migrator_mod.dispose_tenant_engine
            id1_dispose_calls = 0

            async def _fail_post_success_dispose(
                tid: UUID,
                *,
                engine_pool: TenantEnginePool | None = None,
            ) -> bool:
                nonlocal id1_dispose_calls
                if tid == id_1:
                    id1_dispose_calls += 1
                    # 第 1 次在 DDL 前，第 2 次在成功提交后的收尾清理
                    if id1_dispose_calls == 2:
                        raise RuntimeError("pool_dispose_secret_host=10.0.0.1")
                return await orig_dispose(tid, engine_pool=engine_pool)

            monkeypatch.setattr(migrator_mod, "dispose_tenant_engine", _fail_post_success_dispose)
            out_1, err_1 = io.StringIO(), io.StringIO()
            rc_1 = cli_main(
                ["tenants", "migrate"],
                settings=settings_1,
                alembic_config=cfg_1,
                stdout=out_1,
                stderr=err_1,
            )
            monkeypatch.setattr(migrator_mod, "dispose_tenant_engine", orig_dispose)

            assert rc_1 == 1
            assert err_1.getvalue() == ""
            assert f"[失败] {code_1}" in out_1.getvalue()
            assert "租户库迁移已完成但清理缓存连接池失败" in out_1.getvalue()
            assert "pool_dispose_secret_host" not in out_1.getvalue()
            assert f"[成功] {code_2}" in out_1.getvalue()

            async def _verify_1() -> None:
                eng = create_platform_engine(plat_url_1)
                fac = create_platform_session_factory(eng)
                try:
                    async with fac() as sess:
                        t_1 = await sess.get(Tenant, id_1, populate_existing=True)
                        t_2 = await sess.get(Tenant, id_2, populate_existing=True)
                        assert t_1 is not None
                        assert t_2 is not None
                        # 保留已提交的真实版本与已完成状态，且绝无虚假 tenant.migration_failed 审计
                        assert t_1.schema_revision == head_1
                        assert t_1.migration_status is TenantMigrationStatus.COMPLETED
                        assert t_1.lifecycle_status is TenantLifecycleStatus.READY
                        assert t_2.schema_revision == head_1
                        audits = (await sess.execute(select(PlatformAuditLog))).scalars().all()
                        assert audits == []
                finally:
                    await eng.dispose()

            _run_async(_verify_1())
        finally:
            _run_async(drop_tenant_database(plat_url_1, tenant_id=id_1, tenant_code=code_1))
            _run_async(drop_tenant_database(plat_url_1, tenant_id=id_2, tenant_code=code_2))

    # 场景 ②：首次提交 migrating 后最终写回发生 lock_timeout -> 如实汇报 status_persisted=None，后续租户成功
    with temporary_platform_database(platform_admin_url) as (plat_db_2, plat_url_2):
        try:

            async def _scenario_2() -> None:
                eng = create_platform_engine(plat_url_2)
                fac = create_platform_session_factory(eng)
                try:
                    await create_tenant_database(plat_url_2, tenant_id=id_1, tenant_code=code_1)
                    await create_tenant_database(plat_url_2, tenant_id=id_2, tenant_code=code_2)
                    async with fac() as sess:
                        await _seed_tenant(
                            sess, tenant_id=id_1, code=code_1, lifecycle_status=TenantLifecycleStatus.READY
                        )
                        await _seed_tenant(
                            sess, tenant_id=id_2, code=code_2, lifecycle_status=TenantLifecycleStatus.READY
                        )
                    await migrate_tenant(id_1, platform_engine=eng)
                    await migrate_tenant(id_2, platform_engine=eng)
                finally:
                    await dispose_all_tenant_engines()
                    await eng.dispose()

                admin_eng = create_engine(platform_admin_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
                try:
                    with admin_eng.connect() as conn:
                        conn.execute(text(f"ALTER DATABASE \"{plat_db_2}\" SET lock_timeout = '150ms'"))
                finally:
                    admin_eng.dispose()

                # 在 id_1 提交 migrating 后、DDL 前开启独立行锁持有者阻塞其最终写回
                orig_dispose_2 = migrator_mod.dispose_tenant_engine
                holder_eng_2 = create_engine(plat_url_2, poolclass=NullPool)
                holder_conn_2 = holder_eng_2.connect()
                holder_txn_2 = holder_conn_2.begin()
                locked_after_migrating = False

                async def _lock_row_after_migrating(
                    tid: UUID,
                    *,
                    engine_pool: TenantEnginePool | None = None,
                ) -> bool:
                    nonlocal locked_after_migrating
                    if tid == id_1 and not locked_after_migrating:
                        locked_after_migrating = True
                        holder_conn_2.execute(
                            text("SELECT id FROM tenants WHERE id = :tid FOR UPDATE"),
                            {"tid": id_1},
                        )
                    return await orig_dispose_2(tid, engine_pool=engine_pool)

                monkeypatch.setattr(migrator_mod, "dispose_tenant_engine", _lock_row_after_migrating)
                run_eng = create_platform_engine(plat_url_2)
                try:
                    summary = await migrate_all_tenants(platform_engine=run_eng, alembic_config=cfg_2)
                finally:
                    monkeypatch.setattr(migrator_mod, "dispose_tenant_engine", orig_dispose_2)
                    holder_txn_2.rollback()
                    holder_conn_2.close()
                    holder_eng_2.dispose()
                    await dispose_all_tenant_engines()
                    await run_eng.dispose()

                assert locked_after_migrating is True
                assert summary.all_succeeded is False
                assert len(summary.results) == 2
                r1, r2 = summary.results
                assert r1.tenant_code == code_1
                assert r1.outcome is TenantMigrationOutcome.FAILED
                assert r1.status_persisted is None
                assert r1.migration_status is TenantMigrationStatus.MIGRATING
                assert r1.error_message is not None
                assert "SQLSTATE 55P03" in r1.error_message
                assert "平台库已置为迁移中" in r1.error_message
                assert "平台库状态未更新" not in r1.error_message

                assert r2.tenant_code == code_2
                assert r2.outcome is TenantMigrationOutcome.SUCCEEDED
                assert r2.schema_revision == head_2

            _run_async(_scenario_2())
        finally:
            _run_async(drop_tenant_database(plat_url_2, tenant_id=id_1, tenant_code=code_1))
            _run_async(drop_tenant_database(plat_url_2, tenant_id=id_2, tenant_code=code_2))

    # 场景 ③：最终状态已提交后锁连接关闭失败 -> 保留已提交版本与 status_persisted=True（非“未更新”），后续租户成功
    # 场景 ④：枚举成功后平台拒绝新连接（SQLSTATE 53300）-> 立即终止批处理，不继续迁移后续租户
    with temporary_platform_database(platform_admin_url) as (_plat_db_3, plat_url_3):
        settings_3 = _make_settings(plat_url_3)
        try:

            async def _prep_3() -> None:
                eng = create_platform_engine(plat_url_3)
                fac = create_platform_session_factory(eng)
                try:
                    await create_tenant_database(plat_url_3, tenant_id=id_1, tenant_code=code_1)
                    await create_tenant_database(plat_url_3, tenant_id=id_2, tenant_code=code_2)
                    async with fac() as sess:
                        await _seed_tenant(
                            sess, tenant_id=id_1, code=code_1, lifecycle_status=TenantLifecycleStatus.READY
                        )
                        await _seed_tenant(
                            sess, tenant_id=id_2, code=code_2, lifecycle_status=TenantLifecycleStatus.READY
                        )
                    await migrate_tenant(id_1, platform_engine=eng)
                    await migrate_tenant(id_2, platform_engine=eng)
                finally:
                    await dispose_all_tenant_engines()
                    await eng.dispose()

            _run_async(_prep_3())

            # ③ 锁连接关闭失败
            orig_release_3 = migrator_mod._release_lock_connection

            async def _fail_release_for_id1(
                lock_conn: AsyncConnection,
                *,
                lock_key: int | None,
                tenant_id: UUID,
            ) -> None:
                await orig_release_3(lock_conn, lock_key=lock_key, tenant_id=tenant_id)
                if tenant_id == id_1:
                    raise RuntimeError("lock_conn_close_failed_internal")

            monkeypatch.setattr(migrator_mod, "_release_lock_connection", _fail_release_for_id1)
            eng_3 = create_platform_engine(plat_url_3)
            try:
                summary_3 = _run_async(migrate_all_tenants(platform_engine=eng_3, alembic_config=cfg_3))
            finally:
                monkeypatch.setattr(migrator_mod, "_release_lock_connection", orig_release_3)
                _run_async(dispose_all_tenant_engines())
                _run_async(eng_3.dispose())

            assert summary_3.all_succeeded is False
            r3_1, r3_2 = summary_3.results
            assert r3_1.outcome is TenantMigrationOutcome.FAILED
            assert r3_1.status_persisted is True
            assert r3_1.schema_revision == head_3
            assert r3_1.migration_status is TenantMigrationStatus.COMPLETED
            assert r3_1.error_message is not None
            assert "租户库迁移状态已提交但释放锁连接失败" in r3_1.error_message
            assert "平台库状态未更新" not in r3_1.error_message
            assert r3_2.outcome is TenantMigrationOutcome.SUCCEEDED
            assert r3_2.schema_revision == head_3

            # ④ 模拟枚举后平台连接耗尽（SQLSTATE 53300）：立即中止批处理，不继续迁移 id_2
            # 先将 id_2 恢复回 base_head 以确认批处理绝未执行到 id_2
            orig_impl = migrator_mod._migrate_tenant_impl
            invoked_ids: list[UUID] = []

            class _FakeTooManyConnections(pg_errors.TooManyConnections):
                sqlstate = "53300"

            async def _raise_53300_on_first(
                tid: UUID,
                **kwargs: object,
            ) -> object:
                invoked_ids.append(tid)
                raise _FakeTooManyConnections("FATAL: sorry, too many clients already")

            monkeypatch.setattr(migrator_mod, "_migrate_tenant_impl", _raise_53300_on_first)
            out_4, err_4 = io.StringIO(), io.StringIO()
            rc_4 = cli_main(
                ["tenants", "migrate"],
                settings=settings_3,
                alembic_config=cfg_3,
                stdout=out_4,
                stderr=err_4,
            )
            monkeypatch.setattr(migrator_mod, "_migrate_tenant_impl", orig_impl)

            assert rc_4 == 1
            assert invoked_ids == [id_1]
            assert out_4.getvalue() == ""
            assert "SQLSTATE 53300" in err_4.getvalue()
            assert "数据库连接数已达上限" in err_4.getvalue()
            assert "too many clients" not in err_4.getvalue()
            assert base_head != head_3
        finally:
            _run_async(drop_tenant_database(plat_url_3, tenant_id=id_1, tenant_code=code_1))
            _run_async(drop_tenant_database(plat_url_3, tenant_id=id_2, tenant_code=code_2))

    _assert_databases_absent(platform_admin_url, [db_1, db_2])


def test_regression_r3_1_cancel_after_migrating_commit_before_session_exit_and_batch_cancel_with_lock_timeout(
    platform_admin_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """【第 3 轮｜项 2 收口】首笔提交后 session 退出取消确定收尾，以及批量取消叠加 lock_timeout 不启下一租户。"""
    import app.tenancy.migrator as migrator_mod

    base_head = get_tenant_schema_head()
    code_1 = _random_code("a_r3c")
    code_2 = _random_code("b_r3c")
    id_1 = uuid4()
    id_2 = uuid4()
    db_1 = tenant_database_name(code_1)
    db_2 = tenant_database_name(code_2)

    extra_cfg, _ = _build_test_alembic_config_with_extra_revision(
        tmp_path,
        revision_id="9900aabbcc95",
        upgrade_body='    op.create_table("test_r3_cancel_tbl", sa.Column("id", sa.Integer(), primary_key=True))',
    )

    # ① 首笔 migrating 提交已对独立连接可见、原 session 尚未退出时发送取消 -> 确定收尾、锁释放、传播 CancelledError
    with temporary_platform_database(platform_admin_url) as (_plat_db_1, plat_url_1):
        try:

            async def _scenario_session_exit_cancel() -> None:
                platform_engine = create_platform_engine(plat_url_1)
                orig_factory_fn = migrator_mod.create_platform_session_factory
                real_factory = orig_factory_fn(platform_engine)
                try:
                    await create_tenant_database(plat_url_1, tenant_id=id_1, tenant_code=code_1)
                    async with real_factory() as sess:
                        await _seed_tenant(
                            sess, tenant_id=id_1, code=code_1, lifecycle_status=TenantLifecycleStatus.READY
                        )
                    await migrate_tenant(id_1, platform_engine=platform_engine)

                    in_first_aexit = asyncio.Event()
                    block_first_aexit = asyncio.Event()
                    first_session_intercepted = False

                    class _InterceptingSessionContext:
                        def __init__(self, inner_cm: AsyncSession) -> None:
                            self._inner_cm = inner_cm

                        async def __aenter__(self) -> AsyncSession:
                            return await self._inner_cm.__aenter__()

                        async def __aexit__(
                            self,
                            exc_type: type[BaseException] | None,
                            exc: BaseException | None,
                            tb: object,
                        ) -> object:
                            nonlocal first_session_intercepted
                            if not first_session_intercepted:
                                first_session_intercepted = True
                                # 确认首笔 migrating 提交已对独立连接可见，但原 session 尚未完成 __aexit__
                                check_eng = create_engine(plat_url_1, poolclass=NullPool)
                                try:
                                    with check_eng.connect() as conn:
                                        status_val = conn.execute(
                                            text("SELECT migration_status FROM tenants WHERE id = :tid"),
                                            {"tid": id_1},
                                        ).scalar_one()
                                        assert str(status_val) == TenantMigrationStatus.MIGRATING.value
                                finally:
                                    check_eng.dispose()
                                in_first_aexit.set()
                                try:
                                    await block_first_aexit.wait()
                                finally:
                                    await self._inner_cm.__aexit__(exc_type, exc, tb)
                            return await self._inner_cm.__aexit__(exc_type, exc, tb)

                    def _wrapped_factory(eng: AsyncEngine) -> Callable[[], _InterceptingSessionContext]:
                        base_fac = orig_factory_fn(eng)

                        def _make_cm() -> _InterceptingSessionContext:
                            return _InterceptingSessionContext(base_fac())

                        return _make_cm

                    monkeypatch.setattr(migrator_mod, "create_platform_session_factory", _wrapped_factory)
                    lock_key_1 = tenant_migration_lock_key(id_1)
                    task = asyncio.create_task(
                        migrate_tenant(id_1, platform_engine=platform_engine, alembic_config=extra_cfg)
                    )
                    await asyncio.wait_for(in_first_aexit.wait(), timeout=10.0)

                    # 在原 session 退出前发送取消
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task

                    monkeypatch.setattr(migrator_mod, "create_platform_session_factory", orig_factory_fn)
                    assert _count_advisory_lock_sync(plat_url_1, lock_key_1) == 0

                    async with real_factory() as verify_sess:
                        row = await verify_sess.get(Tenant, id_1, populate_existing=True)
                        assert row is not None
                        assert row.migration_status is TenantMigrationStatus.FAILED
                        assert row.lifecycle_status is TenantLifecycleStatus.MAINTENANCE
                        assert row.migration_error is not None
                        assert "CancelledError" in row.migration_error
                        fail_audit = (
                            await verify_sess.execute(
                                select(PlatformAuditLog).where(
                                    PlatformAuditLog.action == AuditAction.TENANT_MIGRATION_FAILED.value,
                                    PlatformAuditLog.target_id == str(id_1),
                                )
                            )
                        ).scalar_one_or_none()
                        assert fail_audit is not None
                finally:
                    monkeypatch.setattr(migrator_mod, "create_platform_session_factory", orig_factory_fn)
                    await dispose_all_tenant_engines()
                    await platform_engine.dispose()

            _run_async(_scenario_session_exit_cancel())
        finally:
            _run_async(drop_tenant_database(plat_url_1, tenant_id=id_1, tenant_code=code_1))

    # ② 批量迁移首租户最终写回等行锁时取消且 lock_timeout 先触发 -> 优先抛 CancelledError，第二租户未启动
    with temporary_platform_database(platform_admin_url) as (plat_db_2, plat_url_2):
        try:

            async def _scenario_batch_cancel_plus_lock_timeout() -> None:
                setup_eng = create_platform_engine(plat_url_2)
                setup_fac = create_platform_session_factory(setup_eng)
                try:
                    await create_tenant_database(plat_url_2, tenant_id=id_1, tenant_code=code_1)
                    await create_tenant_database(plat_url_2, tenant_id=id_2, tenant_code=code_2)
                    async with setup_fac() as sess:
                        await _seed_tenant(
                            sess, tenant_id=id_1, code=code_1, lifecycle_status=TenantLifecycleStatus.READY
                        )
                        await _seed_tenant(
                            sess, tenant_id=id_2, code=code_2, lifecycle_status=TenantLifecycleStatus.READY
                        )
                    await migrate_tenant(id_1, platform_engine=setup_eng)
                    await migrate_tenant(id_2, platform_engine=setup_eng)
                finally:
                    await dispose_all_tenant_engines()
                    await setup_eng.dispose()

                admin_eng = create_engine(platform_admin_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
                try:
                    with admin_eng.connect() as conn:
                        conn.execute(text(f"ALTER DATABASE \"{plat_db_2}\" SET lock_timeout = '350ms'"))
                finally:
                    admin_eng.dispose()

                orig_dispose = migrator_mod.dispose_tenant_engine
                holder_eng = create_engine(plat_url_2, poolclass=NullPool)
                holder_conn = holder_eng.connect()
                holder_txn = holder_conn.begin()
                holder_blocker_pid = int(holder_conn.execute(text("SELECT pg_backend_pid()")).scalar_one())
                holder_acquired = False

                async def _lock_row_before_final_writeback(
                    tid: UUID,
                    *,
                    engine_pool: TenantEnginePool | None = None,
                ) -> bool:
                    nonlocal holder_acquired
                    if tid == id_1 and not holder_acquired:
                        holder_acquired = True
                        holder_conn.execute(
                            text("SELECT id FROM tenants WHERE id = :tid FOR UPDATE"),
                            {"tid": id_1},
                        )
                    return await orig_dispose(tid, engine_pool=engine_pool)

                monkeypatch.setattr(migrator_mod, "dispose_tenant_engine", _lock_row_before_final_writeback)
                run_eng = create_platform_engine(plat_url_2)
                try:
                    batch_task = asyncio.create_task(
                        migrate_all_tenants(platform_engine=run_eng, alembic_config=extra_cfg)
                    )
                    # 等待首租户 DDL 结束并阻塞在最终写回的 SELECT ... FOR UPDATE 上
                    await asyncio.to_thread(
                        wait_for_lock_waiters,
                        platform_admin_url,
                        blocker_pid=holder_blocker_pid,
                        db_name=plat_db_2,
                    )
                    # 在 lock_timeout 到期前发送外部取消，且保持行锁不放让 lock_timeout 叠加触发
                    batch_task.cancel()

                    with pytest.raises(asyncio.CancelledError):
                        await batch_task
                finally:
                    monkeypatch.setattr(migrator_mod, "dispose_tenant_engine", orig_dispose)
                    holder_txn.rollback()
                    holder_conn.close()
                    holder_eng.dispose()
                    await dispose_all_tenant_engines()
                    await run_eng.dispose()

                assert holder_acquired is True
                assert _count_advisory_lock_sync(plat_url_2, tenant_migration_lock_key(id_1)) == 0
                assert _count_advisory_lock_sync(plat_url_2, tenant_migration_lock_key(id_2)) == 0

                # 验证第二租户完全未启动
                verify_eng = create_platform_engine(plat_url_2)
                verify_fac = create_platform_session_factory(verify_eng)
                try:
                    async with verify_fac() as sess:
                        t_2 = await sess.get(Tenant, id_2, populate_existing=True)
                        assert t_2 is not None
                        assert t_2.schema_revision == base_head
                        assert t_2.migration_status is TenantMigrationStatus.COMPLETED
                finally:
                    await verify_eng.dispose()

                db2_check = create_engine(make_url(plat_url_2).set(database=db_2), poolclass=NullPool)
                try:
                    with db2_check.connect() as conn:
                        assert conn.execute(text("SELECT to_regclass('test_r3_cancel_tbl')")).scalar_one() is None
                finally:
                    db2_check.dispose()

            _run_async(_scenario_batch_cancel_plus_lock_timeout())
        finally:
            _run_async(drop_tenant_database(plat_url_2, tenant_id=id_1, tenant_code=code_1))
            _run_async(drop_tenant_database(plat_url_2, tenant_id=id_2, tenant_code=code_2))

    _assert_databases_absent(platform_admin_url, [db_1, db_2])


def test_regression_r3_2_in_executor_precheck_53300_aborts_batch_and_lock_not_acquired_close_error(
    platform_admin_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """【第 3 轮｜项 7 收口】真实执行器内部预检抛 53300 中止批处理，以及未取锁关连接失败不声称已提交。"""
    import psycopg.errors as pg_errors

    import app.tenancy.migrator as migrator_mod
    import app.tenancy.routing as routing_mod

    base_head = get_tenant_schema_head()
    code_1 = _random_code("a_r3p")
    code_2 = _random_code("b_r3p")
    id_1 = uuid4()
    id_2 = uuid4()
    db_1 = tenant_database_name(code_1)
    db_2 = tenant_database_name(code_2)

    extra_cfg, _ = _build_test_alembic_config_with_extra_revision(
        tmp_path,
        revision_id="9900aabbcc96",
        upgrade_body='    op.create_table("test_r3_precheck_tbl", sa.Column("id", sa.Integer(), primary_key=True))',
    )

    class _FakeTooManyConnections(pg_errors.TooManyConnections):
        sqlstate = "53300"

    with temporary_platform_database(platform_admin_url) as (_plat_db, plat_url):
        settings = _make_settings(plat_url)
        try:

            async def _setup() -> None:
                eng = create_platform_engine(plat_url)
                fac = create_platform_session_factory(eng)
                try:
                    await create_tenant_database(plat_url, tenant_id=id_1, tenant_code=code_1)
                    await create_tenant_database(plat_url, tenant_id=id_2, tenant_code=code_2)
                    async with fac() as sess:
                        await _seed_tenant(
                            sess, tenant_id=id_1, code=code_1, lifecycle_status=TenantLifecycleStatus.READY
                        )
                        await _seed_tenant(
                            sess, tenant_id=id_2, code=code_2, lifecycle_status=TenantLifecycleStatus.READY
                        )
                    await migrate_tenant(id_1, platform_engine=eng)
                    await migrate_tenant(id_2, platform_engine=eng)
                finally:
                    await dispose_all_tenant_engines()
                    await eng.dispose()

            _run_async(_setup())

            # ① 不替换 migrate_tenant，而是在真实执行器内部调用的平台预检 verify_tenant_database_identity 处注入 53300
            orig_verify = routing_mod.verify_tenant_database_identity
            verify_called_for: list[UUID] = []

            async def _precheck_raise_53300(
                platform_conn_or_session: AsyncSession | AsyncConnection,
                *,
                tenant_id: UUID,
                database_name: str,
            ) -> None:
                verify_called_for.append(tenant_id)
                if tenant_id == id_1:
                    raise _FakeTooManyConnections("FATAL: sorry, too many clients already")
                await orig_verify(platform_conn_or_session, tenant_id=tenant_id, database_name=database_name)

            monkeypatch.setattr(routing_mod, "verify_tenant_database_identity", _precheck_raise_53300)
            out_buf, err_buf = io.StringIO(), io.StringIO()
            rc = cli_main(
                ["tenants", "migrate"],
                settings=settings,
                alembic_config=extra_cfg,
                stdout=out_buf,
                stderr=err_buf,
            )
            monkeypatch.setattr(routing_mod, "verify_tenant_database_identity", orig_verify)

            assert rc == 1
            assert verify_called_for == [id_1]
            assert out_buf.getvalue() == ""
            assert "SQLSTATE 53300" in err_buf.getvalue()
            assert "数据库连接数已达上限" in err_buf.getvalue()
            assert "too many clients" not in err_buf.getvalue()
            assert _count_advisory_lock_sync(plat_url, tenant_migration_lock_key(id_1)) == 0

            async def _verify_no_false_failure_and_t2_untouched() -> None:
                eng = create_platform_engine(plat_url)
                fac = create_platform_session_factory(eng)
                try:
                    async with fac() as sess:
                        t_1 = await sess.get(Tenant, id_1, populate_existing=True)
                        t_2 = await sess.get(Tenant, id_2, populate_existing=True)
                        assert t_1 is not None
                        assert t_2 is not None
                        # 健康租户 1 未被误转为维护中，租户 2 未执行迁移，审计表无虚假 tenant.migration_failed
                        assert t_1.lifecycle_status is TenantLifecycleStatus.READY
                        assert t_2.schema_revision == base_head
                        assert t_2.lifecycle_status is TenantLifecycleStatus.READY
                        audits = (await sess.execute(select(PlatformAuditLog))).scalars().all()
                        assert audits == []
                finally:
                    await eng.dispose()

            _run_async(_verify_no_false_failure_and_t2_untouched())

            db2_check = create_engine(make_url(plat_url).set(database=db_2), poolclass=NullPool)
            try:
                with db2_check.connect() as conn:
                    assert conn.execute(text("SELECT to_regclass('test_r3_precheck_tbl')")).scalar_one() is None
            finally:
                db2_check.dispose()

            # ② 未取得咨询锁（独立连接持锁）只读查询状态后关闭连接失败 -> 明确汇报未提交状态（status_persisted=False）
            lock_key_2 = tenant_migration_lock_key(id_2)
            orig_release = migrator_mod._release_lock_connection

            async def _fail_release_no_lock(
                lock_conn: AsyncConnection,
                *,
                lock_key: int | None,
                tenant_id: UUID,
            ) -> None:
                await orig_release(lock_conn, lock_key=lock_key, tenant_id=tenant_id)
                if tenant_id == id_2:
                    raise RuntimeError("close_read_only_lock_conn_err")

            holder_eng = create_engine(plat_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
            try:
                with holder_eng.connect() as holder_conn:
                    assert holder_conn.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": lock_key_2}).scalar_one()
                    monkeypatch.setattr(migrator_mod, "_release_lock_connection", _fail_release_no_lock)
                    try:

                        async def _call_without_lock() -> object:
                            eng = create_platform_engine(plat_url)
                            try:
                                return await migrate_tenant(id_2, platform_engine=eng)
                            finally:
                                await eng.dispose()

                        res = _run_async(_call_without_lock())
                    finally:
                        monkeypatch.setattr(migrator_mod, "_release_lock_connection", orig_release)
                        holder_conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": lock_key_2})
            finally:
                holder_eng.dispose()

            assert _count_advisory_lock_sync(plat_url, lock_key_2) == 0
            assert isinstance(res, TenantMigrationResult)
            assert res.outcome is TenantMigrationOutcome.FAILED
            assert res.status_persisted is False
            assert res.error_message is not None
            assert "租户库迁移未提交状态且释放锁连接失败" in res.error_message
            assert "状态已提交" not in res.error_message
        finally:
            _run_async(drop_tenant_database(plat_url, tenant_id=id_1, tenant_code=code_1))
            _run_async(drop_tenant_database(plat_url, tenant_id=id_2, tenant_code=code_2))

    _assert_databases_absent(platform_admin_url, [db_1, db_2])


def test_lock_release_failure_preserves_intermediate_state() -> None:
    """中间状态的结果转换单测，真实连接释放失败和提交失败另有集成覆盖。"""
    import app.tenancy.migrator as migrator

    current = TenantMigrationResult(
        tenant_id=uuid4(),
        tenant_code="intermediate",
        database_name="tenant_intermediate",
        outcome=TenantMigrationOutcome.IN_PROGRESS,
        previous_revision="prior",
        schema_revision="prior",
        previous_lifecycle_status=TenantLifecycleStatus.READY,
        lifecycle_status=TenantLifecycleStatus.MAINTENANCE,
        migration_status=TenantMigrationStatus.MIGRATING,
        status_persisted=None,
    )
    result = migrator._lock_release_failure(
        current, migrator._MigrationCommitStage.MIGRATING_COMMITTED, RuntimeError("internal_marker")
    )
    assert result.outcome is TenantMigrationOutcome.FAILED
    assert result.status_persisted is None
    assert result.migration_status is TenantMigrationStatus.MIGRATING
    assert result.schema_revision == current.schema_revision
    assert result.lifecycle_status is current.lifecycle_status
    assert result.tenant_id == current.tenant_id
    assert result.error_message is not None
    assert "已置为迁移中但释放锁连接失败" in result.error_message
    assert "internal_marker" not in result.error_message


@pytest.mark.parametrize(
    "fault", ["writeback", "catalog_cancel", "platform_unavailable", "after_commit", "caller_cancel"]
)
def test_migration_finalization_releases_pool_and_resumes_once(
    platform_admin_url: str,
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
) -> None:
    """核对数据库预检、目录、平台回写和提交后退出各阶段的资源归还、实际状态与单租户续跑。"""
    from unittest.mock import DEFAULT, AsyncMock

    import psycopg.errors as pg_errors
    from sqlalchemy.ext.asyncio import async_sessionmaker

    import app.tenancy.migrator as migrator

    tenant_id = uuid4()
    code = _random_code("final")
    with temporary_platform_database(platform_admin_url, use_template=False) as (_, platform_url):

        async def scenario() -> None:
            pool = TenantEnginePool()
            engine = create_platform_engine(platform_url)
            factory = create_platform_session_factory(engine)
            try:
                await create_tenant_database(platform_url, tenant_id=tenant_id, tenant_code=code)
                async with factory() as session:
                    await _seed_tenant(
                        session, tenant_id=tenant_id, code=code, lifecycle_status=TenantLifecycleStatus.READY
                    )
                original_lock = migrator._lock_tenant_row
                lock_calls = 0
                sync = AsyncMock(wraps=migrator.sync_permission_catalog)

                async def lock_row(session: AsyncSession, tid: UUID) -> Tenant:
                    nonlocal lock_calls
                    lock_calls += 1
                    if lock_calls == 2 and fault == "writeback":
                        assert pool.get_engine(tid) is not None
                        raise pg_errors.LockNotAvailable("模拟平台终态回写超时")
                    if lock_calls == 2 and fault == "after_commit":
                        original_close = session.close

                        async def fail_close() -> None:
                            await original_close()
                            raise RuntimeError("模拟终态提交后会话退出失败")

                        monkeypatch.setattr(session, "close", fail_close)
                    return await original_lock(session, tid)

                if fault == "catalog_cancel":
                    sync.side_effect = [asyncio.CancelledError("目录任务自行取消"), DEFAULT]

                if fault == "caller_cancel":
                    caller = asyncio.current_task()

                    async def cancel_caller(*args: object, **kwargs: object) -> object:
                        assert caller is not None
                        caller.cancel("外层取消")
                        await asyncio.sleep(0)
                        caller.cancel("外层重复取消")
                        return DEFAULT

                    sync.side_effect = cancel_caller

                check = migrator._precheck_tenant_database_connection

                async def precheck(
                    *,
                    tenant_id: UUID,
                    expected_database_name: str,
                    session_factory: async_sessionmaker[AsyncSession],
                    engine_pool: TenantEnginePool | None,
                ) -> None:
                    await check(
                        tenant_id=tenant_id,
                        expected_database_name=expected_database_name,
                        session_factory=session_factory,
                        engine_pool=engine_pool,
                    )
                    if fault == "platform_unavailable":
                        assert pool.get_engine(tenant_id) is not None
                        raise pg_errors.TooManyConnections("模拟平台不可用")

                with monkeypatch.context() as patch:
                    patch.setattr(migrator, "_lock_tenant_row", lock_row)
                    patch.setattr(migrator, "sync_permission_catalog", sync)
                    patch.setattr(migrator, "_precheck_tenant_database_connection", precheck)
                    if fault == "writeback":
                        summary = await migrate_all_tenants(platform_engine=engine, engine_pool=pool)
                        assert len(summary.failed) == 1
                        assert summary.failed[0].status_persisted is None
                        assert summary.failed[0].migration_status is TenantMigrationStatus.MIGRATING
                        assert "55P03" in (summary.failed[0].error_message or "")
                    elif fault == "after_commit":
                        summary = await migrate_all_tenants(platform_engine=engine, engine_pool=pool)
                        assert len(summary.failed) == 1
                        assert summary.failed[0].status_persisted is True
                        assert summary.failed[0].migration_status is TenantMigrationStatus.COMPLETED
                        assert summary.failed[0].schema_revision == get_tenant_schema_head()
                    elif fault == "caller_cancel":
                        with pytest.raises(asyncio.CancelledError, match="外层取消"):
                            await migrate_tenant(tenant_id, platform_engine=engine, engine_pool=pool)
                    elif fault == "platform_unavailable":
                        with pytest.raises(pg_errors.TooManyConnections):
                            await migrate_all_tenants(platform_engine=engine, engine_pool=pool)
                    else:
                        with pytest.raises(asyncio.CancelledError, match="目录任务自行取消"):
                            await migrate_tenant(tenant_id, platform_engine=engine, engine_pool=pool)
                assert sync.await_count == (0 if fault == "platform_unavailable" else 1)
                assert _count_advisory_lock_sync(platform_url, tenant_migration_lock_key(tenant_id)) == 0
                assert pool.active_tenant_ids() == ()
                async with factory() as session:
                    row = await session.get(Tenant, tenant_id)
                    assert row is not None
                    committed = fault in {"after_commit", "caller_cancel"}
                    assert row.schema_revision == (get_tenant_schema_head() if committed else None)
                    if committed:
                        assert row.lifecycle_status is TenantLifecycleStatus.READY
                        assert row.migration_status is TenantMigrationStatus.COMPLETED
                    elif fault == "catalog_cancel":
                        assert row.lifecycle_status is TenantLifecycleStatus.MAINTENANCE
                        assert row.migration_status is TenantMigrationStatus.FAILED
                    else:
                        assert row.lifecycle_status is TenantLifecycleStatus.READY
                        assert row.migration_status is TenantMigrationStatus.MIGRATING
                resumed = await migrate_tenant(tenant_id, platform_engine=engine, engine_pool=pool)
                assert resumed.outcome is TenantMigrationOutcome.SUCCEEDED
                assert resumed.recovered_from_maintenance is (fault == "catalog_cancel")
                assert resumed.schema_revision == get_tenant_schema_head()
                assert resumed.lifecycle_status is TenantLifecycleStatus.READY
                assert pool.active_tenant_ids() == ()
                async with factory() as session:
                    expected = [AuditAction.TENANT_MIGRATION_FAILED.value, AuditAction.TENANT_MIGRATION_RECOVERED.value]
                    actions = await session.scalars(
                        select(PlatformAuditLog.action).where(PlatformAuditLog.action.in_(expected))
                    )
                    assert sorted(actions) == (sorted(expected) if fault == "catalog_cancel" else [])
            finally:
                await pool.dispose_all()
                await engine.dispose()

        try:
            _run_async(scenario())
        finally:
            _force_drop_database_if_exists(platform_admin_url, tenant_database_name(code))


@pytest.mark.parametrize("failure", ["connection", "engine", "both"])
def test_migration_reports_cleanup_errors_during_unwind(
    platform_admin_url: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, failure: str
) -> None:
    """主异常与清理异常同时出现时，区分两种清理错误，延迟取消优先，日志不含驱动原文。"""
    import psycopg.errors as pg_errors

    import app.tenancy.migrator as migrator

    tenant_id = uuid4()
    with temporary_platform_database(platform_admin_url, use_template=False) as (_, platform_url):

        async def scenario() -> None:
            engine = create_platform_engine(platform_url)
            caller = asyncio.current_task()
            release = migrator._release_lock_connection
            dispose = AsyncEngine.dispose

            async def close_connection(conn: AsyncConnection, *, lock_key: int | None, tenant_id: UUID) -> None:
                await release(conn, lock_key=lock_key, tenant_id=tenant_id)
                if failure == "both":
                    assert caller is not None
                    caller.cancel("外层取消")
                    await asyncio.sleep(0)
                if failure != "engine":
                    raise pg_errors.LockNotAvailable("测试驱动原文-连接")

            async def dispose_engine(target: AsyncEngine, close: bool = True) -> None:
                await dispose(target, close=close)
                if target is not engine and failure != "connection":
                    raise pg_errors.QueryCanceled("测试驱动原文-引擎")

            try:
                with monkeypatch.context() as patch:
                    patch.setattr(migrator, "_release_lock_connection", close_connection)
                    patch.setattr(AsyncEngine, "dispose", dispose_engine)
                    if failure == "both":
                        with pytest.raises(asyncio.CancelledError, match="外层取消"):
                            await migrate_tenant(tenant_id, platform_engine=engine)
                    else:
                        with pytest.raises(migrator.TenantNotFoundError):
                            await migrate_tenant(tenant_id, platform_engine=engine)
            finally:
                await engine.dispose()

        with caplog.at_level(logging.ERROR, logger=migrator.__name__):
            _run_async(scenario())
        assert _count_advisory_lock_sync(platform_url, tenant_migration_lock_key(tenant_id)) == 0
        records = [r for r in caplog.records if getattr(r, "tenant_id", None) == str(tenant_id)]
        cleanup = [r for r in records if hasattr(r, "cleanup_step")]
        expected = []
        if failure != "engine":
            expected.append(("lock_connection", "LockNotAvailable", "55P03"))
        if failure != "connection":
            expected.append(("lock_engine", "QueryCanceled", "57014"))
        assert [
            (r.__dict__["cleanup_step"], r.__dict__["error_type"], r.__dict__["sqlstate"]) for r in cleanup
        ] == expected
        assert all(r.__dict__["commit_stage"] == "none" for r in cleanup)
        if failure == "both":
            assert any(getattr(r, "error_type", None) == "TenantNotFoundError" for r in records)
        assert "已完成解锁" not in caplog.text
        assert "测试驱动原文" not in str([r.__dict__ for r in records])
