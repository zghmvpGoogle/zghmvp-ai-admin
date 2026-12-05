"""可用租户管理员跨库锁守卫、多部门域分配剔除、并发防归零与加载器快照前置条件测试（INV-10）。"""

import asyncio
import contextlib
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, select, text, update
from sqlalchemy.exc import DBAPIError

import app.modules.tenants.service as tenants_service
from app.auth.catalog_sync import TENANT_ADMIN_ROLE_CODE
from app.auth.permissions import USER_EMPLOYEE_READ, PermissionScope, list_permission_codes
from app.auth.policy_loader import load_raw_grants
from app.auth.policy_version import is_policy_version_locked
from app.auth.tenant_admins import (
    LAST_TENANT_ADMIN_MESSAGE,
    count_available_tenant_admins,
    ensure_tenant_admin_remains,
    tenant_admin_guard_lock_key,
)
from app.core.errors import AppError, ErrorCode
from app.core.security import hash_password
from app.db.platform.accounts import PlatformAccount, PlatformAdmin, PlatformAdminStatus
from app.db.platform.plans import Plan, PlanStatus
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.platform.tenants import (
    ProvisioningStepKey,
    ProvisioningStepStatus,
    Tenant,
    TenantLifecycleStatus,
    TenantMembership,
    TenantMembershipStatus,
    TenantProvisioningStep,
)
from app.db.tenant.departments import Department
from app.db.tenant.departments import DepartmentClosure as DepartmentClosureRow
from app.db.tenant.employees import Employee, EmployeeType
from app.db.tenant.rbac import (
    EmployeeDenyRule,
    EmployeeRoleAssignment,
    Role,
    TenantDenyRuleType,
)
from app.modules.tenants.schemas import PROVISIONING_STEPS, TenantProvisionPayload
from app.tenancy import (
    TenantEnginePool,
    dispose_all_tenant_engines,
    drop_tenant_database,
    open_tenant_session,
    tenant_database_name,
)
from tests.conftest import temporary_platform_database
from tests.support.pg import async_wait_for_lock_waiters, wait_advisory_lock_count


async def _setup_tenant_with_two_admins(
    p_url: str,
    *,
    suffix: str,
    pool: TenantEnginePool,
) -> tuple[UUID, str, str, UUID, UUID, UUID, UUID, UUID, UUID]:
    """开通真实租户并准备两名可用租户管理员 A1（初始管理员）与 A2。"""
    tenant_code = f"admguard_{suffix}"
    db_name = tenant_database_name(tenant_code)
    tenant_id = uuid4()
    attempt_id = uuid4()

    engine = create_platform_engine(p_url)
    factory = create_platform_session_factory(engine)
    try:
        async with factory() as p_sess:
            op = PlatformAccount(
                username=f"op_{suffix}",
                display_name="运维员",
                email=f"op_{suffix}@example.com",
                password_hash=hash_password("Pass#2026!"),
                password_change_required=False,
            )
            acc_a1 = PlatformAccount(
                username=f"a1_{suffix}",
                display_name="管理员甲",
                email=f"a1_{suffix}@example.com",
                password_hash=hash_password("Pass#2026!"),
                password_change_required=False,
            )
            acc_a2 = PlatformAccount(
                username=f"a2_{suffix}",
                display_name="管理员乙",
                email=f"a2_{suffix}@example.com",
                password_hash=hash_password("Pass#2026!"),
                password_change_required=False,
            )
            plan = Plan(
                code=f"plan_{suffix}",
                name="标准套餐",
                status=PlanStatus.ENABLED,
                permission_codes=list(list_permission_codes(scope=PermissionScope.TENANT)),
            )
            p_sess.add_all([op, acc_a1, acc_a2, plan])
            await p_sess.flush()
            p_sess.add(PlatformAdmin(account_id=op.id, status=PlatformAdminStatus.ENABLED))
            p_sess.add(
                Tenant(
                    id=tenant_id,
                    code=tenant_code,
                    name="双管理员测试租户",
                    plan_id=plan.id,
                    lifecycle_status=TenantLifecycleStatus.PROVISIONING,
                    database_name=db_name,
                    initial_admin_account_id=acc_a1.id,
                    provisioning_attempt_id=attempt_id,
                    initiated_by_account_id=op.id,
                )
            )
            for step_num, step_key, _title in PROVISIONING_STEPS:
                p_sess.add(
                    TenantProvisioningStep(
                        tenant_id=tenant_id,
                        step_number=step_num,
                        step_key=ProvisioningStepKey(step_key),
                        status=ProvisioningStepStatus.PENDING,
                    )
                )
            op_id = op.id
            a1_acc_id = acc_a1.id
            a2_acc_id = acc_a2.id
            await p_sess.commit()

        assert await tenants_service.execute_tenant_provisioning(
            platform_session_factory=factory,
            payload=TenantProvisionPayload(
                payload_version=1,
                tenant_id=tenant_id,
                attempt_id=attempt_id,
                initiated_by_account_id=op_id,
            ),
            engine_pool=pool,
        )

        async with factory() as p_sess:
            p_sess.add(
                TenantMembership(
                    account_id=a2_acc_id,
                    tenant_id=tenant_id,
                    status=TenantMembershipStatus.ACTIVE,
                )
            )
            await p_sess.commit()

        async with (
            factory() as p_sess,
            open_tenant_session(tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
        ):
            root_dept = (await t_sess.execute(select(Department).where(Department.parent_id.is_(None)))).scalar_one()
            sys_emp = (
                await t_sess.execute(select(Employee).where(Employee.employee_type == EmployeeType.SYSTEM.value))
            ).scalar_one()
            admin_role = (await t_sess.execute(select(Role).where(Role.code == TENANT_ADMIN_ROLE_CODE))).scalar_one()
            emp_a1 = (await t_sess.execute(select(Employee).where(Employee.account_id == a1_acc_id))).scalar_one()
            assign_a1 = (
                await t_sess.execute(
                    select(EmployeeRoleAssignment).where(EmployeeRoleAssignment.employee_id == emp_a1.id)
                )
            ).scalar_one()

            emp_a2 = Employee(
                id=uuid4(),
                account_id=a2_acc_id,
                employee_type=EmployeeType.MEMBER.value,
                employee_no="ADMIN2",
                primary_department_id=root_dept.id,
                display_name="管理员乙",
            )
            t_sess.add(emp_a2)
            await t_sess.flush()

            assign_a2 = EmployeeRoleAssignment(
                id=uuid4(),
                employee_id=emp_a2.id,
                role_id=admin_role.id,
                department_id=root_dept.id,
                created_by_employee_id=sys_emp.id,
            )
            t_sess.add(assign_a2)
            await t_sess.commit()
            return (
                tenant_id,
                tenant_code,
                db_name,
                a1_acc_id,
                emp_a1.id,
                assign_a1.id,
                a2_acc_id,
                emp_a2.id,
                assign_a2.id,
            )
    finally:
        await engine.dispose()


def test_inv10_concurrent_admin_reducing_ops_serialize_via_advisory_lock_without_toctou(
    platform_admin_url: str,
) -> None:
    """INV-10：两笔并发减管理员操作（op1 撤 A1 角色 vs op2 停 A2 成员）严格串行，仅一笔成功且最终计数为 1。"""
    suffix = uuid4().hex[:6]

    with temporary_platform_database(platform_admin_url) as (p_db_name, p_url):

        async def _scenario() -> None:
            pool = TenantEnginePool()
            engine = create_platform_engine(p_url)
            factory = create_platform_session_factory(engine)
            (
                tenant_id,
                tenant_code,
                db_name,
                _a1_acc_id,
                _a1_emp_id,
                a1_assign_id,
                a2_acc_id,
                _a2_emp_id,
                _a2_assign_id,
            ) = await _setup_tenant_with_two_admins(p_url, suffix=suffix, pool=pool)
            lock_key = tenant_admin_guard_lock_key(tenant_id)

            op1_locked = asyncio.Event()
            release_op1_commit = asyncio.Event()
            op1_platform_pid: int | None = None

            async def _op1_revoke_a1_assignment() -> str:
                nonlocal op1_platform_pid
                async with (
                    factory() as p_sess_1,
                    open_tenant_session(tenant_id, platform_session=p_sess_1, engine_pool=pool) as t_sess_1,
                ):
                    avail = await count_available_tenant_admins(p_sess_1, t_sess_1, tenant_id=tenant_id)
                    assert avail.count == 2
                    ensure_tenant_admin_remains(avail, excluded_assignment_ids={a1_assign_id})

                    op1_platform_pid = int((await p_sess_1.execute(text("SELECT pg_backend_pid()"))).scalar_one())
                    await t_sess_1.execute(
                        delete(EmployeeRoleAssignment).where(EmployeeRoleAssignment.id == a1_assign_id)
                    )
                    op1_locked.set()
                    await release_op1_commit.wait()

                    # 严格遵守跨库提交顺序：先提交租户库，最后提交平台库释放 K_tenant
                    await t_sess_1.commit()
                    await p_sess_1.commit()
                    return "succeeded"

            async def _op2_disable_a2_membership() -> tuple[str, int | None, str | None]:
                async with (
                    factory() as p_sess_2,
                    open_tenant_session(tenant_id, platform_session=p_sess_2, engine_pool=pool) as t_sess_2,
                ):
                    try:
                        avail = await count_available_tenant_admins(p_sess_2, t_sess_2, tenant_id=tenant_id)
                        ensure_tenant_admin_remains(avail, removed_account_ids={a2_acc_id})
                        locked_mem = (
                            await p_sess_2.execute(
                                select(TenantMembership)
                                .where(
                                    TenantMembership.tenant_id == tenant_id,
                                    TenantMembership.account_id == a2_acc_id,
                                )
                                .with_for_update(key_share=True)
                            )
                        ).scalar_one()
                        locked_mem.status = TenantMembershipStatus.DISABLED
                        await t_sess_2.commit()
                        await p_sess_2.commit()
                        return ("succeeded", None, None)
                    except AppError as exc:
                        await t_sess_2.rollback()
                        await p_sess_2.rollback()
                        return (exc.code.value, exc.status_code, exc.message)

            try:
                t1 = asyncio.create_task(_op1_revoke_a1_assignment())
                await op1_locked.wait()
                assert op1_platform_pid is not None

                # 确认 op1 已持有平台库 K_tenant 咨询锁
                await asyncio.to_thread(
                    wait_advisory_lock_count,
                    platform_admin_url,
                    lock_key=lock_key,
                    expected_count=1,
                    granted=True,
                    db_name=p_db_name,
                )

                t2 = asyncio.create_task(_op2_disable_a2_membership())
                # 使用真实 PG 18 pg_blocking_pids 屏障确认 op2 阻塞在 op1 平台连接所持咨询锁上（禁止 sleep）
                waiters = await async_wait_for_lock_waiters(
                    platform_admin_url,
                    blocker_pid=op1_platform_pid,
                    expected_count=1,
                    db_name=p_db_name,
                )
                assert len(waiters) == 1

                release_op1_commit.set()
                res_1, res_2 = await asyncio.gather(t1, t2)
                assert res_1 == "succeeded"
                assert res_2 == (ErrorCode.LAST_TENANT_ADMIN.value, 409, LAST_TENANT_ADMIN_MESSAGE)

                # 核对最终双库一致性：仅剩 1 名可用租户管理员（A2）
                async with (
                    factory() as p_sess_chk,
                    open_tenant_session(tenant_id, platform_session=p_sess_chk, engine_pool=pool) as t_sess_chk,
                ):
                    final_avail = await count_available_tenant_admins(p_sess_chk, t_sess_chk, tenant_id=tenant_id)
                    assert final_avail.count == 1
                    assert final_avail.account_ids == frozenset({a2_acc_id})
                    await t_sess_chk.rollback()
                    await p_sess_chk.rollback()
            finally:
                await pool.dispose_all()
                await dispose_all_tenant_engines()
                with contextlib.suppress(Exception):
                    await drop_tenant_database(
                        engine.url,
                        tenant_id=tenant_id,
                        tenant_code=tenant_code,
                        database_name=db_name,
                    )
                await engine.dispose()

        asyncio.run(_scenario())


def test_inv10_preconditions_multi_domain_assignments_deny_rules_and_loader_snapshot_guards(
    platform_admin_url: str,
) -> None:
    """INV-10 扩展：前置条件校验、同管理员跨双域分配剔除单行放行/全剔拦截、拒绝规则不影响身份、加载器快照守卫。"""
    suffix = uuid4().hex[:6]

    with temporary_platform_database(platform_admin_url) as (_p_db_name, p_url):

        async def _scenario() -> None:
            pool = TenantEnginePool()
            engine = create_platform_engine(p_url)
            factory = create_platform_session_factory(engine)
            (
                tenant_id,
                tenant_code,
                db_name,
                a1_acc_id,
                a1_emp_id,
                a1_assign_root,
                a2_acc_id,
                _a2_emp_id,
                _a2_assign_id,
            ) = await _setup_tenant_with_two_admins(p_url, suffix=suffix, pool=pool)

            try:
                # 1) 前置条件：租户会话已开启事务时调用 count_available_tenant_admins 立即抛 RuntimeError
                async with (
                    factory() as p_sess,
                    open_tenant_session(tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
                ):
                    await t_sess.execute(text("SELECT 1"))
                    assert t_sess.in_transaction() is True
                    with pytest.raises(RuntimeError, match="必须在租户库事务起点调用"):
                        await count_available_tenant_admins(p_sess, t_sess, tenant_id=tenant_id)
                    await t_sess.rollback()
                    await p_sess.rollback()

                # 2) 前置条件：平台事务非 READ COMMITTED 时立即抛 RuntimeError
                async with (
                    factory() as p_sess,
                    open_tenant_session(tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
                ):
                    await p_sess.rollback()
                    async with p_sess.begin():
                        await p_sess.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
                        with pytest.raises(RuntimeError, match="READ COMMITTED"):
                            await count_available_tenant_admins(p_sess, t_sess, tenant_id=tenant_id)

                # 3) 先停用 A2 使租户仅剩 A1 一名可用管理员；再给 A1 增加第二个部门域的 tenant_admin 分配与拒绝规则
                async with factory() as p_sess:
                    await p_sess.execute(
                        update(TenantMembership)
                        .where(TenantMembership.tenant_id == tenant_id, TenantMembership.account_id == a2_acc_id)
                        .values(status=TenantMembershipStatus.DISABLED)
                    )
                    await p_sess.commit()

                async with (
                    factory() as p_sess,
                    open_tenant_session(tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
                ):
                    root_dept = (
                        await t_sess.execute(select(Department).where(Department.parent_id.is_(None)))
                    ).scalar_one()
                    sys_emp = (
                        await t_sess.execute(
                            select(Employee).where(Employee.employee_type == EmployeeType.SYSTEM.value)
                        )
                    ).scalar_one()
                    admin_role = (
                        await t_sess.execute(select(Role).where(Role.code == TENANT_ADMIN_ROLE_CODE))
                    ).scalar_one()

                    east_dept = Department(id=uuid4(), parent_id=root_dept.id, name="华东部")
                    t_sess.add(east_dept)
                    await t_sess.flush()
                    t_sess.add_all(
                        [
                            DepartmentClosureRow(ancestor_id=east_dept.id, descendant_id=east_dept.id, depth=0),
                            DepartmentClosureRow(ancestor_id=root_dept.id, descendant_id=east_dept.id, depth=1),
                        ]
                    )

                    a1_assign_east = EmployeeRoleAssignment(
                        id=uuid4(),
                        employee_id=a1_emp_id,
                        role_id=admin_role.id,
                        department_id=east_dept.id,
                        created_by_employee_id=sys_emp.id,
                    )
                    # 给 A1 添加拒绝规则：GLOSSARY 规定拒绝规则不移除可用租户管理员计数身份
                    deny_rule = EmployeeDenyRule(
                        employee_id=a1_emp_id,
                        department_id=None,
                        rule_type=TenantDenyRuleType.PERMISSION.value,
                        permission_code=USER_EMPLOYEE_READ,
                        created_by_employee_id=sys_emp.id,
                    )
                    t_sess.add_all([a1_assign_east, deny_rule])
                    a1_assign_east_id = a1_assign_east.id
                    await t_sess.commit()

                async with (
                    factory() as p_sess,
                    open_tenant_session(tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
                ):
                    avail = await count_available_tenant_admins(p_sess, t_sess, tenant_id=tenant_id)
                    assert avail.count == 1
                    assert avail.account_ids == frozenset({a1_acc_id})
                    assert avail.employee_ids == frozenset({a1_emp_id})
                    assert len(avail.assignment_rows) == 2

                    # 仅撤销其中一个部门域上的分配行 -> A1 仍在另一部门域持有 tenant_admin，允许执行
                    ensure_tenant_admin_remains(avail, excluded_assignment_ids={a1_assign_root})
                    ensure_tenant_admin_remains(avail, excluded_assignment_ids={a1_assign_east_id})

                    # 同时撤销全部两行分配、移除该员工或停用该账号 -> 均触发 LAST_TENANT_ADMIN (409)
                    for kwargs in (
                        {"excluded_assignment_ids": {a1_assign_root, a1_assign_east_id}},
                        {"removed_employee_ids": {a1_emp_id}},
                        {"removed_account_ids": {a1_acc_id}},
                    ):
                        with pytest.raises(AppError) as exc_info:
                            ensure_tenant_admin_remains(avail, **kwargs)  # type: ignore[arg-type]
                        assert exc_info.value.code is ErrorCode.LAST_TENANT_ADMIN
                        assert exc_info.value.status_code == 409

                    await t_sess.rollback()
                    await p_sess.rollback()

                # 4) 验证 policy_loader 的只读事务隔离级别守卫与读写事务自动持锁及事务结束解锁复位
                async with (
                    factory() as p_sess,
                    open_tenant_session(tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
                ):
                    async with t_sess.begin():
                        await t_sess.execute(text("SET TRANSACTION READ ONLY"))
                        with pytest.raises(RuntimeError, match="REPEATABLE READ"):
                            await load_raw_grants(t_sess, employee_id=a1_emp_id)

                    # 读写事务下调用 load_raw_grants 自动获取 FOR NO KEY UPDATE 并在 commit 后清除锁标记
                    assert is_policy_version_locked(t_sess) is False
                    loaded = await load_raw_grants(t_sess, employee_id=a1_emp_id)
                    assert loaded.policy_version == 3
                    assert is_policy_version_locked(t_sess) is True
                    await t_sess.commit()
                    assert is_policy_version_locked(t_sess) is False
            finally:
                await pool.dispose_all()
                await dispose_all_tenant_engines()
                with contextlib.suppress(Exception):
                    await drop_tenant_database(
                        engine.url,
                        tenant_id=tenant_id,
                        tenant_code=tenant_code,
                        database_name=db_name,
                    )
                await engine.dispose()

        asyncio.run(_scenario())


def test_b5_count_available_tenant_admins_acquires_and_holds_tenant_policy_version_row_lock(
    platform_admin_url: str,
) -> None:
    """B5 回归：真实 PG 18 锁等待屏障验证守卫先取平台库 K_tenant，再取并持续持有租户库 policy_version 行写锁。"""
    suffix = uuid4().hex[:6]

    with temporary_platform_database(platform_admin_url) as (p_db_name, p_url):

        async def _scenario() -> None:
            pool = TenantEnginePool()
            engine = create_platform_engine(p_url)
            factory = create_platform_session_factory(engine)
            (
                tenant_id,
                tenant_code,
                db_name,
                *_rest,
            ) = await _setup_tenant_with_two_admins(p_url, suffix=suffix, pool=pool)
            lock_key = tenant_admin_guard_lock_key(tenant_id)

            try:
                async with (
                    factory() as p_blocker_lookup,
                    open_tenant_session(tenant_id, platform_session=p_blocker_lookup, engine_pool=pool) as blocker_sess,
                    factory() as p_sess,
                    open_tenant_session(tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
                ):
                    if p_blocker_lookup.in_transaction():
                        await p_blocker_lookup.rollback()

                    blocker_tenant_pid = int((await blocker_sess.execute(text("SELECT pg_backend_pid()"))).scalar_one())
                    await blocker_sess.execute(text("SELECT version FROM policy_version WHERE id = 1 FOR SHARE"))

                    assert t_sess.in_transaction() is False
                    _ = (await p_sess.execute(text("SELECT pg_backend_pid()"))).scalar_one()

                    guard_task = asyncio.create_task(count_available_tenant_admins(p_sess, t_sess, tenant_id=tenant_id))

                    await asyncio.to_thread(
                        wait_advisory_lock_count,
                        platform_admin_url,
                        lock_key=lock_key,
                        expected_count=1,
                        granted=True,
                        db_name=p_db_name,
                    )

                    tenant_waiters = await async_wait_for_lock_waiters(
                        platform_admin_url,
                        blocker_pid=blocker_tenant_pid,
                        expected_count=1,
                        db_name=db_name,
                    )
                    assert len(tenant_waiters) == 1
                    assert guard_task.done() is False

                    await blocker_sess.rollback()
                    avail = await guard_task
                    assert avail.count == 2
                    assert is_policy_version_locked(t_sess) is True

                    with pytest.raises(DBAPIError):
                        await blocker_sess.execute(
                            text("SELECT version FROM policy_version WHERE id = 1 FOR SHARE NOWAIT")
                        )
                    await blocker_sess.rollback()

                    await t_sess.rollback()
                    await p_sess.rollback()
                    assert is_policy_version_locked(t_sess) is False
                    ver = (
                        await blocker_sess.execute(
                            text("SELECT version FROM policy_version WHERE id = 1 FOR SHARE NOWAIT")
                        )
                    ).scalar_one()
                    assert int(ver) == 3
                    await blocker_sess.rollback()
            finally:
                await pool.dispose_all()
                await dispose_all_tenant_engines()
                with contextlib.suppress(Exception):
                    await drop_tenant_database(
                        engine.url,
                        tenant_id=tenant_id,
                        tenant_code=tenant_code,
                        database_name=db_name,
                    )
                await engine.dispose()

        asyncio.run(_scenario())
