"""S2-T1 平台库迁移、Procrastinate 结构与真实 PostgreSQL 18 约束测试。"""

import asyncio
import importlib.metadata
from collections.abc import Coroutine
from pathlib import Path
from uuid import UUID, uuid4

import procrastinate
import pytest
from alembic import command
from alembic.config import Config
from procrastinate.schema import SchemaManager
from sqlalchemy import Connection, create_engine, inspect, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.pool import NullPool

from app.db.platform.accounts import PlatformAccount
from app.db.platform.base import PlatformBase
from app.db.platform.models import load_platform_models
from app.db.platform.plans import (
    DEFAULT_AI_MONTHLY_TOKEN_QUOTA,
    DEFAULT_AI_REQUESTS_PER_USER_PER_MINUTE,
    DEFAULT_MAX_CONCURRENT_TASKS,
    DEFAULT_MAX_USERS,
    DEFAULT_STORAGE_QUOTA_GB,
    Plan,
    PlanStatus,
)
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.platform.task_dispatches import TaskDispatch
from app.db.platform.tenants import (
    ProvisioningStepKey,
    ProvisioningStepStatus,
    Tenant,
    TenantLifecycleStatus,
    TenantMembership,
    TenantMembershipStatus,
    TenantMigrationStatus,
    TenantProvisioningStep,
)
from app.db.tenant.base import TenantBase
from app.db.tenant.models import load_tenant_models
from tests.conftest import ALEMBIC_INI, BACKEND_DIR, temporary_platform_database

_PREVIOUS_PLATFORM_REVISION = "b576e8202ba1"
_PROCRASTINATE_SCHEMA_SNAPSHOT = BACKEND_DIR / "migrations" / "platform" / "sql" / "procrastinate_3_12_0_schema.sql"
_LOCKED_PROCRASTINATE_VERSION = "3.12.0"


def _run_async(coro: Coroutine[object, object, None]) -> None:
    asyncio.run(coro)


def _constraint_name(exc_info: pytest.ExceptionInfo[IntegrityError]) -> str | None:
    orig = exc_info.value.orig
    diag = getattr(orig, "diag", None)
    return getattr(diag, "constraint_name", None)


def _psycopg_conninfo(sqlalchemy_url: str) -> str:
    parsed = make_url(sqlalchemy_url)
    return parsed.set(drivername="postgresql").render_as_string(hide_password=False)


def _collect_procrastinate_catalog(conn: Connection) -> dict[str, set[str]]:
    tables = {
        row[0]
        for row in conn.execute(
            text("SELECT tablename FROM pg_tables WHERE schemaname = 'public' AND tablename LIKE 'procrastinate_%'")
        ).all()
    }
    columns = {
        f"{row[0]}.{row[1]}:{row[2]}"
        for row in conn.execute(
            text(
                "SELECT table_name, column_name, udt_name FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name LIKE 'procrastinate_%'"
            )
        ).all()
    }
    indexes = {
        row[0]
        for row in conn.execute(
            text("SELECT indexname FROM pg_indexes WHERE schemaname = 'public' AND tablename LIKE 'procrastinate_%'")
        ).all()
    }
    types = {
        row[0]
        for row in conn.execute(
            text(
                "SELECT t.typname FROM pg_type t "
                "JOIN pg_namespace n ON n.oid = t.typnamespace "
                "WHERE n.nspname = 'public' AND t.typname LIKE 'procrastinate_%' "
                "AND t.typtype IN ('e', 'c')"
            )
        ).all()
    }
    functions = {
        row[0]
        for row in conn.execute(
            text(
                "SELECT p.oid::regprocedure::text FROM pg_proc p "
                "JOIN pg_namespace n ON n.oid = p.pronamespace "
                "WHERE n.nspname = 'public' AND p.proname LIKE 'procrastinate_%'"
            )
        ).all()
    }
    triggers = {
        f"{row[0]}.{row[1]}"
        for row in conn.execute(
            text(
                "SELECT c.relname, tg.tgname FROM pg_trigger tg "
                "JOIN pg_class c ON c.oid = tg.tgrelid "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'public' AND NOT tg.tgisinternal "
                "AND tg.tgname LIKE 'procrastinate_%'"
            )
        ).all()
    }
    return {
        "tables": tables,
        "columns": columns,
        "indexes": indexes,
        "types": types,
        "functions": functions,
        "triggers": triggers,
    }


async def _create_account(session: AsyncSession, suffix: str) -> PlatformAccount:
    account = PlatformAccount(
        username=f"user_{suffix}",
        display_name=f"测试账号_{suffix}",
        email=f"user_{suffix}@example.com",
        password_hash="$argon2id$v=19$m=65536,t=3,p=4$dummy$hash",
    )
    session.add(account)
    await session.flush()
    return account


async def _create_plan(session: AsyncSession, code: str, name: str = "基础套餐") -> Plan:
    plan = Plan(code=code, name=name)
    session.add(plan)
    await session.flush()
    return plan


def test_platform_models_registered_and_isolated_from_tenant_and_procrastinate() -> None:
    loaded_platform = set(load_platform_models())
    load_tenant_models()

    assert {
        "app.db.platform.task_dispatches",
        "app.db.platform.plans",
        "app.db.platform.tenants",
    }.issubset(loaded_platform)

    platform_tables = set(PlatformBase.metadata.tables)
    assert {
        "task_dispatches",
        "plans",
        "tenants",
        "tenant_provisioning_steps",
        "tenant_memberships",
    }.issubset(platform_tables)
    assert not any(name.startswith(("procrastinate_", "idx_procrastinate_")) for name in platform_tables)
    assert platform_tables.isdisjoint(set(TenantBase.metadata.tables))


def test_procrastinate_schema_snapshot_matches_locked_version_and_official_installer(
    platform_admin_url: str,
    platform_db_url: str,
) -> None:
    assert importlib.metadata.version("procrastinate") == _LOCKED_PROCRASTINATE_VERSION
    assert Path(_PROCRASTINATE_SCHEMA_SNAPSHOT).read_text(encoding="utf-8") == SchemaManager.get_schema()

    async def _verify_official() -> None:
        # 1. 在 Alembic 升级后的平台库上使用 Procrastinate 官方连接器校验连通与基础操作
        conninfo = _psycopg_conninfo(platform_db_url)
        async with procrastinate.App(connector=procrastinate.PsycopgConnector(conninfo=conninfo)).open_async() as app:
            assert await app.check_connection_async() is True
            worker_id = await app.job_manager.register_worker()
            assert worker_id > 0
            await app.job_manager.update_heartbeat(worker_id)
            await app.job_manager.unregister_worker(worker_id)

        # 2. 对比 Alembic 安装结果与官方 SchemaManager.apply_schema_async() 安装的全新空库目录完全一致
        admin_url = make_url(platform_admin_url)
        ref_db = f"test_procrastinate_ref_{uuid4().hex[:10]}"
        admin_engine = create_engine(admin_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
        created = False
        try:
            with admin_engine.connect() as admin_conn:
                admin_conn.execute(text(f'CREATE DATABASE "{ref_db}"'))
                created = True

            ref_url = admin_url.set(database=ref_db).render_as_string(hide_password=False)
            ref_conninfo = _psycopg_conninfo(ref_url)
            async with procrastinate.App(
                connector=procrastinate.PsycopgConnector(conninfo=ref_conninfo)
            ).open_async() as ref_app:
                await ref_app.schema_manager.apply_schema_async()
                assert await ref_app.check_connection_async() is True

            migrated_engine = create_engine(platform_db_url, poolclass=NullPool)
            ref_engine = create_engine(ref_url, poolclass=NullPool)
            try:
                with migrated_engine.connect() as migrated_conn, ref_engine.connect() as ref_conn:
                    assert _collect_procrastinate_catalog(migrated_conn) == _collect_procrastinate_catalog(ref_conn)
            finally:
                migrated_engine.dispose()
                ref_engine.dispose()
        finally:
            if created:
                with admin_engine.connect() as admin_conn:
                    admin_conn.execute(text(f'DROP DATABASE IF EXISTS "{ref_db}" WITH (FORCE)'))
            admin_engine.dispose()

    _run_async(_verify_official())


def test_s2_platform_schema_enums_unique_indexes_and_partial_downgrade_reupgrade(
    platform_admin_url: str,
    platform_db_url: str,
) -> None:
    engine = create_engine(platform_db_url, poolclass=NullPool)
    try:
        inspector = inspect(engine)
        tables = set(inspector.get_table_names())
        assert {
            "procrastinate_jobs",
            "procrastinate_events",
            "procrastinate_periodic_defers",
            "procrastinate_workers",
            "task_dispatches",
            "plans",
            "tenants",
            "tenant_provisioning_steps",
            "tenant_memberships",
        }.issubset(tables)

        with engine.connect() as conn:
            # 枚举精确核对：“expired”不入库存储
            lifecycle_labels = [
                row[0]
                for row in conn.execute(
                    text(
                        "SELECT enumlabel FROM pg_enum "
                        "WHERE enumtypid = 'tenant_lifecycle_status'::regtype "
                        "ORDER BY enumsortorder"
                    )
                ).all()
            ]
            migration_labels = [
                row[0]
                for row in conn.execute(
                    text(
                        "SELECT enumlabel FROM pg_enum "
                        "WHERE enumtypid = 'tenant_migration_status'::regtype "
                        "ORDER BY enumsortorder"
                    )
                ).all()
            ]
            assert lifecycle_labels == ["provisioning", "failed", "ready", "maintenance", "disabled"]
            assert migration_labels == ["pending", "migrating", "completed", "failed"]

            # 确认 PG 18 原生 NULLS NOT DISTINCT 标志生效
            nulls_not_distinct = conn.execute(
                text(
                    "SELECT i.indnullsnotdistinct FROM pg_index i "
                    "JOIN pg_class c ON c.oid = i.indexrelid "
                    "WHERE c.relname = 'uq_task_dispatches_tenant_business_op'"
                )
            ).scalar_one()
            assert nulls_not_distinct is True

            # 确认 tenants.database_name 唯一约束存在
            tenant_uqs = {
                row[0]
                for row in conn.execute(
                    text("SELECT conname FROM pg_constraint WHERE conrelid = 'tenants'::regclass AND contype = 'u'")
                ).all()
            }
            assert {"uq_tenants_code", "uq_tenants_database_name"}.issubset(tenant_uqs)
    finally:
        engine.dispose()

    # 精确回滚本修订到 S1-T2 修订并重新升级，验证无残留且 alembic check 通过
    with temporary_platform_database(platform_admin_url) as (_db_name, temp_db_url):
        temp_engine = create_engine(temp_db_url, poolclass=NullPool)
        try:
            with temp_engine.connect() as conn:
                cfg = Config(str(ALEMBIC_INI), ini_section="platform")
                cfg.attributes["connection"] = conn
                command.downgrade(cfg, _PREVIOUS_PLATFORM_REVISION)

            with temp_engine.connect() as conn:
                remaining_tables = set(inspect(conn).get_table_names())
                assert "platform_accounts" in remaining_tables
                assert remaining_tables.isdisjoint(
                    {
                        "task_dispatches",
                        "plans",
                        "tenants",
                        "tenant_provisioning_steps",
                        "tenant_memberships",
                    }
                )
                catalog = _collect_procrastinate_catalog(conn)
                assert all(len(items) == 0 for items in catalog.values()), f"回滚后仍有 Procrastinate 残留：{catalog}"

                cfg = Config(str(ALEMBIC_INI), ini_section="platform")
                cfg.attributes["connection"] = conn
                command.upgrade(cfg, "head")
                command.check(cfg)
        finally:
            temp_engine.dispose()


def test_task_dispatches_unique_nulls_not_distinct_and_checks(platform_db_url: str) -> None:
    async def _scenario() -> None:
        engine = create_platform_engine(platform_db_url)
        factory = create_platform_session_factory(engine)
        tenant_a = uuid4()
        tenant_b = uuid4()
        shared_op = uuid4()
        platform_op = uuid4()
        try:
            # 1. 同一 business_op_id 在不同租户下、及平台级（tenant_id=NULL）下允许共存
            async with factory() as session:
                session.add_all(
                    [
                        TaskDispatch(
                            tenant_id=tenant_a,
                            business_op_id=shared_op,
                            task_name="tenants.provision",
                            procrastinate_job_id=101,
                        ),
                        TaskDispatch(
                            tenant_id=tenant_b,
                            business_op_id=shared_op,
                            task_name="tenants.provision",
                            procrastinate_job_id=None,
                        ),
                        TaskDispatch(
                            tenant_id=None,
                            business_op_id=platform_op,
                            task_name="platform.cleanup",
                            procrastinate_job_id=202,
                        ),
                    ]
                )
                await session.commit()

            # 2. 同租户 + 同业务操作编号重复被拒
            async with factory() as session:
                session.add(
                    TaskDispatch(
                        tenant_id=tenant_a,
                        business_op_id=shared_op,
                        task_name="tenants.provision",
                    )
                )
                with pytest.raises(IntegrityError) as exc_dup_tenant:
                    await session.commit()
                assert _constraint_name(exc_dup_tenant) == "uq_task_dispatches_tenant_business_op"
                await session.rollback()

            # 3. tenant_id 为空（平台级任务）时，重复 business_op_id 同样被 NULLS NOT DISTINCT 拒绝
            async with factory() as session:
                session.add(
                    TaskDispatch(
                        tenant_id=None,
                        business_op_id=platform_op,
                        task_name="platform.cleanup",
                    )
                )
                with pytest.raises(IntegrityError) as exc_dup_null:
                    await session.commit()
                assert _constraint_name(exc_dup_null) == "uq_task_dispatches_tenant_business_op"
                await session.rollback()

            # 4. 空任务名与非正任务编号被 CHECK 约束拒绝
            async with factory() as session:
                session.add(TaskDispatch(tenant_id=None, business_op_id=uuid4(), task_name="   "))
                with pytest.raises(IntegrityError) as exc_blank:
                    await session.commit()
                assert _constraint_name(exc_blank) == "ck_task_dispatches_task_name_not_blank"
                await session.rollback()

            async with factory() as session:
                session.add(
                    TaskDispatch(
                        tenant_id=None,
                        business_op_id=uuid4(),
                        task_name="platform.cleanup",
                        procrastinate_job_id=0,
                    )
                )
                with pytest.raises(IntegrityError) as exc_job_id:
                    await session.commit()
                assert _constraint_name(exc_job_id) == "ck_task_dispatches_procrastinate_job_id_positive"
                await session.rollback()
        finally:
            await engine.dispose()

    _run_async(_scenario())


def test_plans_defaults_uniqueness_format_and_quota_bounds(platform_db_url: str) -> None:
    async def _scenario() -> None:
        engine = create_platform_engine(platform_db_url)
        factory = create_platform_session_factory(engine)
        suffix = uuid4().hex[:6]
        try:
            # 1. 默认配额与边界值（含 BigInteger 100 亿上限与 0 下限）
            async with factory() as session:
                default_plan = Plan(code=f"basic_{suffix}", name="基础套餐")
                max_plan = Plan(
                    code=f"max_{suffix}",
                    name="顶配套餐",
                    status=PlanStatus.DISABLED,
                    permission_codes=["user:employee:read"],
                    max_users=100_000,
                    storage_quota_gb=10_240,
                    max_concurrent_tasks=50,
                    ai_monthly_token_quota=10_000_000_000,
                    ai_requests_per_user_per_minute=600,
                    version=1,
                )
                min_plan = Plan(
                    code=f"min_{suffix}",
                    name="最低配额套餐",
                    max_users=1,
                    storage_quota_gb=1,
                    max_concurrent_tasks=1,
                    ai_monthly_token_quota=0,
                    ai_requests_per_user_per_minute=1,
                )
                session.add_all([default_plan, max_plan, min_plan])
                await session.commit()
                await session.refresh(default_plan)

                assert default_plan.status == PlanStatus.ENABLED
                assert default_plan.permission_codes == []
                assert default_plan.max_users == DEFAULT_MAX_USERS
                assert default_plan.storage_quota_gb == DEFAULT_STORAGE_QUOTA_GB
                assert default_plan.max_concurrent_tasks == DEFAULT_MAX_CONCURRENT_TASKS
                assert default_plan.ai_monthly_token_quota == DEFAULT_AI_MONTHLY_TOKEN_QUOTA
                assert default_plan.ai_requests_per_user_per_minute == DEFAULT_AI_REQUESTS_PER_USER_PER_MINUTE
                assert default_plan.version == 1

            # 2. 编码重复被拒
            async with factory() as session:
                session.add(Plan(code=f"basic_{suffix}", name="重复编码"))
                with pytest.raises(IntegrityError) as exc_dup:
                    await session.commit()
                assert _constraint_name(exc_dup) == "uq_plans_code"
                await session.rollback()

            # 3. 编码格式非法与非数组权限码被拒
            for bad_code in ("Basic", "1abc", "a", "bad-code"):
                async with factory() as session:
                    session.add(Plan(code=bad_code, name="非法编码"))
                    with pytest.raises(IntegrityError) as exc_fmt:
                        await session.commit()
                    assert _constraint_name(exc_fmt) == "ck_plans_code_format"
                    await session.rollback()

            async with factory() as session:
                with pytest.raises(IntegrityError) as exc_arr:
                    await session.execute(
                        text(
                            "INSERT INTO plans (code, name, permission_codes) VALUES (:code, '非数组权限', '{}'::jsonb)"
                        ),
                        {"code": f"obj_{suffix}"},
                    )
                assert _constraint_name(exc_arr) == "ck_plans_permission_codes_is_array"
                await session.rollback()

            # 4. 5 项配额越界与版本非法均被数据库拒绝
            invalid_cases: list[tuple[dict[str, object], str]] = [
                ({"max_users": 0}, "ck_plans_max_users_range"),
                ({"max_users": 100_001}, "ck_plans_max_users_range"),
                ({"storage_quota_gb": 0}, "ck_plans_storage_quota_gb_range"),
                ({"storage_quota_gb": 10_241}, "ck_plans_storage_quota_gb_range"),
                ({"max_concurrent_tasks": 0}, "ck_plans_max_concurrent_tasks_range"),
                ({"max_concurrent_tasks": 51}, "ck_plans_max_concurrent_tasks_range"),
                ({"ai_monthly_token_quota": -1}, "ck_plans_ai_monthly_token_quota_range"),
                ({"ai_monthly_token_quota": 10_000_000_001}, "ck_plans_ai_monthly_token_quota_range"),
                ({"ai_requests_per_user_per_minute": 0}, "ck_plans_ai_requests_per_user_per_minute_range"),
                ({"ai_requests_per_user_per_minute": 601}, "ck_plans_ai_requests_per_user_per_minute_range"),
                ({"version": 0}, "ck_plans_version_positive"),
            ]
            for idx, (overrides, expected_ck) in enumerate(invalid_cases):
                async with factory() as session:
                    session.add(Plan(code=f"inv_{idx}_{suffix}", name="越界测试", **overrides))
                    with pytest.raises(IntegrityError) as exc_ck:
                        await session.commit()
                    assert _constraint_name(exc_ck) == expected_ck
                    await session.rollback()
        finally:
            await engine.dispose()

    _run_async(_scenario())


def test_tenants_steps_cascade_and_memberships_constraints(platform_db_url: str) -> None:
    async def _scenario() -> None:
        engine = create_platform_engine(platform_db_url)
        factory = create_platform_session_factory(engine)
        suffix = uuid4().hex[:6]
        try:
            async with factory() as session:
                initiator = await _create_account(session, f"init_{suffix}")
                admin_acct = await _create_account(session, f"tadm_{suffix}")
                plan = await _create_plan(session, f"plan_{suffix}")
                await session.commit()
                initiator_id: UUID = initiator.id
                admin_acct_id: UUID = admin_acct.id
                plan_id: UUID = plan.id

            # 1. 新建租户（待创建管理员模式）+ 6 个开通步骤 + 成员关系
            tenant_code = f"acme_{suffix}"
            async with factory() as session:
                tenant = Tenant(
                    code=tenant_code,
                    name="测试租户",
                    plan_id=plan_id,
                    database_name=f"tenant_{tenant_code}",
                    pending_admin_username=f"newadm_{suffix}",
                    pending_admin_display_name="初始租户管理员",
                    pending_admin_email=f"newadm_{suffix}@example.com",
                    pending_admin_password_hash="$argon2id$v=19$m=65536,t=3,p=4$dummy$hash",
                    initiated_by_account_id=initiator_id,
                )
                session.add(tenant)
                await session.flush()
                tenant_id: UUID = tenant.id

                for step_num, step_key in enumerate(ProvisioningStepKey, start=1):
                    session.add(
                        TenantProvisioningStep(
                            tenant_id=tenant_id,
                            step_number=step_num,
                            step_key=step_key,
                            status=ProvisioningStepStatus.PENDING,
                        )
                    )
                session.add(
                    TenantMembership(
                        account_id=admin_acct_id,
                        tenant_id=tenant_id,
                        status=TenantMembershipStatus.ACTIVE,
                    )
                )
                await session.commit()
                await session.refresh(tenant)
                assert tenant.lifecycle_status == TenantLifecycleStatus.PROVISIONING
                assert tenant.migration_status == TenantMigrationStatus.PENDING

            # 2. 租户编码格式非法、编码重复、库名与编码不匹配均被拒绝
            for bad_tenant_code in ("Acme", "1acme", "a", "bad-tenant"):
                async with factory() as session:
                    session.add(
                        Tenant(
                            code=bad_tenant_code,
                            name="非法租户编码",
                            plan_id=plan_id,
                            database_name=f"tenant_{bad_tenant_code}",
                            initiated_by_account_id=initiator_id,
                        )
                    )
                    with pytest.raises(IntegrityError) as exc_bad_code:
                        await session.commit()
                    assert _constraint_name(exc_bad_code) == "ck_tenants_code_format"
                    await session.rollback()

            async with factory() as session:
                session.add(
                    Tenant(
                        code=tenant_code,
                        name="编码重复",
                        plan_id=plan_id,
                        database_name=f"tenant_{tenant_code}",
                        initiated_by_account_id=initiator_id,
                    )
                )
                with pytest.raises(IntegrityError) as exc_dup_code:
                    await session.commit()
                assert _constraint_name(exc_dup_code) in {"uq_tenants_code", "uq_tenants_database_name"}
                await session.rollback()

            async with factory() as session:
                session.add(
                    Tenant(
                        code=f"other_{suffix}",
                        name="库名不匹配",
                        plan_id=plan_id,
                        database_name=f"tenant_{tenant_code}",
                        initiated_by_account_id=initiator_id,
                    )
                )
                with pytest.raises(IntegrityError) as exc_db_match:
                    await session.commit()
                assert _constraint_name(exc_db_match) in {
                    "uq_tenants_database_name",
                    "ck_tenants_database_name_matches_code",
                }
                await session.rollback()

            # 3. 待创建管理员信息半填、或与 initial_admin_account_id 同时存在被拒
            async with factory() as session:
                session.add(
                    Tenant(
                        code=f"half_{suffix}",
                        name="半填待创建管理员",
                        plan_id=plan_id,
                        database_name=f"tenant_half_{suffix}",
                        pending_admin_username="only_username",
                        initiated_by_account_id=initiator_id,
                    )
                )
                with pytest.raises(IntegrityError) as exc_half:
                    await session.commit()
                assert _constraint_name(exc_half) == "ck_tenants_pending_admin_all_or_none"
                await session.rollback()

            async with factory() as session:
                session.add(
                    Tenant(
                        code=f"both_{suffix}",
                        name="两者并存",
                        plan_id=plan_id,
                        database_name=f"tenant_both_{suffix}",
                        initial_admin_account_id=admin_acct_id,
                        pending_admin_username=f"both_{suffix}",
                        pending_admin_display_name="冲突",
                        pending_admin_email=f"both_{suffix}@example.com",
                        pending_admin_password_hash="$argon2id$v=19$m=65536,t=3,p=4$dummy$hash",
                        initiated_by_account_id=initiator_id,
                    )
                )
                with pytest.raises(IntegrityError) as exc_both:
                    await session.commit()
                assert _constraint_name(exc_both) == "ck_tenants_pending_admin_cleared_when_initial_admin_set"
                await session.rollback()

            # 4. 外键拒绝不存在的套餐 / 账号；成员关系复合主键拒绝重复
            async with factory() as session:
                session.add(
                    Tenant(
                        code=f"noplan_{suffix}",
                        name="未知套餐",
                        plan_id=uuid4(),
                        database_name=f"tenant_noplan_{suffix}",
                        initiated_by_account_id=initiator_id,
                    )
                )
                with pytest.raises(IntegrityError) as exc_fk_plan:
                    await session.commit()
                assert _constraint_name(exc_fk_plan) == "fk_tenants_plan_id_plans"
                await session.rollback()

            async with factory() as session:
                session.add(
                    TenantMembership(
                        account_id=admin_acct_id,
                        tenant_id=tenant_id,
                        status=TenantMembershipStatus.DISABLED,
                    )
                )
                with pytest.raises(IntegrityError) as exc_dup_mem:
                    await session.commit()
                assert _constraint_name(exc_dup_mem) == "pk_tenant_memberships"
                await session.rollback()

            async with factory() as session:
                session.add(TenantMembership(account_id=uuid4(), tenant_id=tenant_id))
                with pytest.raises(IntegrityError) as exc_mem_acct_fk:
                    await session.commit()
                assert _constraint_name(exc_mem_acct_fk) == "fk_tenant_memberships_account_id_platform_accounts"
                await session.rollback()

            # 5. 开通步骤序号越界、步骤键错配、负数执行次数被拒
            async with factory() as session:
                session.add(
                    TenantProvisioningStep(
                        tenant_id=tenant_id,
                        step_number=7,
                        step_key=ProvisioningStepKey.MARK_READY,
                    )
                )
                with pytest.raises(IntegrityError) as exc_step_range:
                    await session.commit()
                assert _constraint_name(exc_step_range) in {
                    "ck_tenant_provisioning_steps_step_number_range",
                    "ck_tenant_provisioning_steps_step_number_matches_key",
                }
                await session.rollback()

            async with factory() as session:
                step1 = await session.get(TenantProvisioningStep, (tenant_id, 1))
                assert step1 is not None
                step1.step_key = ProvisioningStepKey.MIGRATE_DATABASE
                with pytest.raises(IntegrityError) as exc_step_pair:
                    await session.commit()
                assert _constraint_name(exc_step_pair) == "ck_tenant_provisioning_steps_step_number_matches_key"
                await session.rollback()

            async with factory() as session:
                step1 = await session.get(TenantProvisioningStep, (tenant_id, 1))
                assert step1 is not None
                step1.attempts = -1
                with pytest.raises(IntegrityError) as exc_step_attempts:
                    await session.commit()
                assert _constraint_name(exc_step_attempts) == "ck_tenant_provisioning_steps_attempts_non_negative"
                await session.rollback()

            # 6. 存在成员关系时删除租户受 RESTRICT 保护；先清理成员关系后删除租户，开通步骤自动级联删除
            async with factory() as session:
                persisted_tenant = await session.get(Tenant, tenant_id)
                assert persisted_tenant is not None
                await session.delete(persisted_tenant)
                with pytest.raises(IntegrityError) as exc_restrict:
                    await session.commit()
                assert _constraint_name(exc_restrict) == "fk_tenant_memberships_tenant_id_tenants"
                await session.rollback()

            async with factory() as session:
                membership = await session.get(TenantMembership, (admin_acct_id, tenant_id))
                assert membership is not None
                await session.delete(membership)
                await session.flush()

                persisted_tenant = await session.get(Tenant, tenant_id)
                assert persisted_tenant is not None
                await session.delete(persisted_tenant)
                await session.commit()

            async with factory() as session:
                remaining_steps = (
                    (
                        await session.execute(
                            select(TenantProvisioningStep).where(TenantProvisioningStep.tenant_id == tenant_id)
                        )
                    )
                    .scalars()
                    .all()
                )
                assert remaining_steps == []
        finally:
            await engine.dispose()

    _run_async(_scenario())
