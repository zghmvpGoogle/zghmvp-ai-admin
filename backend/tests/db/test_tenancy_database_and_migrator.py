"""S2-T5 真实 PostgreSQL 18 建库/删库原语、逐库迁移执行器、并发迁移锁与服务器命令端到端测试。"""

import asyncio
import io
import json
import os
import pwd
import secrets
import shutil
import subprocess
import sys
import threading
from collections.abc import Coroutine
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi import Header
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.pool import NullPool

from app.cli import main as cli_main
from app.core.deps import TenantSessionDep, get_current_tenant_id
from app.core.errors import AppError, ErrorCode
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
    create_tenant_database,
    dispose_all_tenant_engines,
    drop_tenant_database,
    get_tenant_schema_head,
    migrate_all_tenants,
    migrate_tenant,
    open_tenant_session,
    tenant_database_name,
    tenant_identity_marker,
    tenant_migration_lock_key,
)
from app.tenancy.database import format_safe_database_error
from tests.conftest import BACKEND_DIR, temporary_platform_database

_REAL_TENANT_MIGRATIONS_DIR = BACKEND_DIR / "migrations" / "tenant"
_EXTRA_REVISION_ID = "9900aabbcc01"
_LOCK_TEST_REVISION_ID = "9900aabbcc02"

# 并发迁移锁测试使用的跨线程同步事件（由测试专用迁移脚本触发）
_CONCURRENT_MIGRATION_ENTERED: threading.Event | None = None
_CONCURRENT_MIGRATION_RELEASE: threading.Event | None = None


def _run_async[T](coro: Coroutine[object, object, T]) -> T:
    return asyncio.run(coro)


def _real_os_user() -> str:
    return pwd.getpwuid(os.getuid()).pw_name


def _random_code(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex[:8]}"


def _make_settings(platform_db_url: str) -> Settings:
    return Settings(
        platform_database_url=SecretStr(platform_db_url),
        token_signing_key=SecretStr(secrets.token_hex(32)),
        app_env=AppEnv.TEST,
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
    engine = create_engine(admin_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
    try:
        with engine.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)'))
    finally:
        engine.dispose()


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

            def _tenant_from_header(x_test_tenant_id: str = Header()) -> UUID:
                return UUID(x_test_tenant_id)

            app.dependency_overrides[get_current_tenant_id] = _tenant_from_header

            @app.get("/_probe/tenant-items")
            async def _probe_items(tenant_session: TenantSessionDep) -> dict[str, object]:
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

    # 额外验证错误脱敏工具绝不泄露连接串与口令
    leaked_exc = RuntimeError(
        "could not connect to postgresql+psycopg://admin:TopSecret#99!@db.internal:5432/tenant_x "
        "password=AnotherSecret123"
    )
    sanitized = format_safe_database_error(
        leaked_exc,
        prefix="租户库迁移失败",
        secrets_to_redact=("TopSecret#99!", "AnotherSecret123"),
    )
    assert "TopSecret#99!" not in sanitized
    assert "AnotherSecret123" not in sanitized
    assert "postgresql+psycopg://" not in sanitized
    assert sanitized.startswith("租户库迁移失败（RuntimeError）：")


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

                        res = await migrate_tenant(tid, platform_engine=platform_engine, alembic_config=extra_cfg)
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
                "TOKEN_SIGNING_KEY": secrets.token_hex(32),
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
