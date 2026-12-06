"""S3B-P1 真实 PostgreSQL 18 集成测试：双库约束、加载器、valid_until 缓存、委托人实时核验、排障守卫与 grant_guard。"""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, select
from sqlalchemy.exc import IntegrityError

from app.auth.authorization import load_tenant_grants
from app.auth.field_policy import FIELD_EMPLOYEE_PHONE, FieldPolicyLevel
from app.auth.grant_guard import (
    PendingAuthChange,
    ProposedGrant,
    ensure_separation_of_duties,
    ensure_within_operator,
)
from app.auth.guard import build_cli_tenant_context, get_clock
from app.auth.permission_engine import (
    DirectGrantInput,
    DirectGrantType,
    RoleAssignment,
)
from app.auth.permissions import (
    USER_EMPLOYEE_EDIT,
    USER_EMPLOYEE_EXPORT,
    USER_EMPLOYEE_READ,
)
from app.auth.policy_cache import GrantsCache
from app.auth.policy_version import PolicyChangePublisher, bump_policy_version
from app.auth.tenant_audit import TenantAuditAction
from app.core.errors import AppError, ErrorCode
from app.core.settings import Settings
from app.db.platform.accounts import PlatformAccount, PlatformAccountStatus, PlatformAdmin, PlatformAdminStatus
from app.db.platform.approvals import (
    ApprovalAction,
    ApprovalChannel,
    ApprovalMode,
    ApprovalScope,
    ApprovalStatus,
    HighRiskApproval,
)
from app.db.platform.auth_sessions import ServerSession, SessionStatus, SessionType
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.platform.support_access import SupportAccessGrant, SupportMaxFieldLevel
from app.db.platform.tenants import TenantMembership, TenantMembershipStatus
from app.db.tenant.audit import TenantAuditEvent
from app.db.tenant.delegations import Delegation, DelegationDepartment, DelegationPermission, DelegationStatus
from app.db.tenant.exports import ExportJob, ExportJobStatus, ExportScope
from app.db.tenant.grants import SodRule
from app.db.tenant.rbac import EmployeeRoleAssignment, PolicyVersion
from app.main import create_app
from app.tenancy import open_tenant_session
from tests.fixtures.permission_matrix_sample import (
    GOLDEN_ACCOUNT_PASSWORD,
    build_golden_sample,
    cleanup_golden_sample,
)


def test_s3b_dual_db_check_constraints_reject_invalid_rows(platform_db_url: str) -> None:
    """E1：双库全部检查约束与部分唯一索引违规样例均被 PostgreSQL 拒绝。"""

    async def _run() -> None:
        sample = await build_golden_sample(platform_db_url)
        engine = create_platform_engine(platform_db_url)
        factory = create_platform_session_factory(engine)
        now = datetime(2026, 12, 5, 10, 0, 0, tzinfo=UTC)
        try:
            tenant_a = sample.tenants["A"]
            wf_acc = sample.accounts["王芳"]
            zl_acc = sample.accounts["赵磊"]

            # 1) 平台库约束检查
            async with factory() as p_sess:
                # a. banned 账号无 banned_at -> 拒绝
                bad_acc = PlatformAccount(
                    username=f"bad_ban_{uuid4().hex[:6]}",
                    display_name="非法封禁",
                    email=f"bad_ban_{uuid4().hex[:6]}@example.com",
                    password_hash="hash",
                    status=PlatformAccountStatus.BANNED,
                    banned_at=None,
                )
                p_sess.add(bad_acc)
                with pytest.raises(IntegrityError):
                    await p_sess.flush()
                await p_sess.rollback()

                # b. 平台动作配租户模式 -> 拒绝
                p_sess.add(
                    HighRiskApproval(
                        scope=ApprovalScope.PLATFORM.value,
                        action=ApprovalAction.BAN_PLATFORM_ACCOUNT.value,
                        mode=ApprovalMode.TENANT_DUAL.value,
                        status=ApprovalStatus.PENDING.value,
                        target_key=f"account:{wf_acc.account_id}",
                        payload={"account_id": str(wf_acc.account_id)},
                        target_snapshot={"username": wf_acc.username},
                        reason="非法组合",
                        initiator_account_id=tenant_a.initial_admin_account_id,
                        available_approver_count_at_creation=2,
                        created_at=now,
                        expires_at=now + timedelta(hours=24),
                    )
                )
                with pytest.raises(IntegrityError):
                    await p_sess.flush()
                await p_sess.rollback()

                # c. cli 渠道缺命令执行信息 -> 拒绝
                p_sess.add(
                    HighRiskApproval(
                        scope=ApprovalScope.PLATFORM.value,
                        action=ApprovalAction.BAN_PLATFORM_ACCOUNT.value,
                        mode=ApprovalMode.PLATFORM_CLI_SINGLE.value,
                        status=ApprovalStatus.EXECUTED.value,
                        target_key=f"account:{wf_acc.account_id}",
                        payload={"account_id": str(wf_acc.account_id)},
                        target_snapshot={"username": wf_acc.username},
                        reason="缺执行信息",
                        initiator_account_id=tenant_a.initial_admin_account_id,
                        available_approver_count_at_creation=1,
                        approval_channel=ApprovalChannel.CLI.value,
                        created_at=now,
                        expires_at=now + timedelta(hours=24),
                    )
                )
                with pytest.raises(IntegrityError):
                    await p_sess.flush()
                await p_sess.rollback()

                # d. 同 (action, target_key) 两张 pending -> 拒绝
                for _ in range(2):
                    p_sess.add(
                        HighRiskApproval(
                            scope=ApprovalScope.PLATFORM.value,
                            action=ApprovalAction.BAN_PLATFORM_ACCOUNT.value,
                            mode=ApprovalMode.PLATFORM_WEB_DUAL.value,
                            status=ApprovalStatus.PENDING.value,
                            target_key=f"account:{zl_acc.account_id}",
                            payload={"account_id": str(zl_acc.account_id)},
                            target_snapshot={"username": zl_acc.username},
                            reason="重复待审测试",
                            initiator_account_id=tenant_a.initial_admin_account_id,
                            available_approver_count_at_creation=2,
                            created_at=now,
                            expires_at=now + timedelta(hours=24),
                        )
                    )
                with pytest.raises(IntegrityError):
                    await p_sess.flush()
                await p_sess.rollback()

                # e. 排障会话非 tenant 类型 -> 拒绝
                grant = SupportAccessGrant(
                    tenant_id=tenant_a.tenant_id,
                    platform_admin_account_id=tenant_a.initial_admin_account_id,
                    grantor_account_id=wf_acc.account_id,
                    grantor_employee_id=wf_acc.employee_ids_by_tenant["A"],
                    permission_codes=[USER_EMPLOYEE_READ],
                    department_ids=[],
                    max_field_level=SupportMaxFieldLevel.MASK.value,
                    reason="排障测试",
                    created_at=now,
                    expires_at=now + timedelta(hours=2),
                )
                p_sess.add(grant)
                await p_sess.flush()
                p_sess.add(
                    ServerSession(
                        account_id=tenant_a.initial_admin_account_id,
                        session_type=SessionType.PLATFORM,
                        current_tenant_id=None,
                        support_grant_id=grant.id,
                        refresh_token_hash="a" * 64,
                        idle_expires_at=now + timedelta(hours=1),
                        absolute_expires_at=now + timedelta(hours=8),
                    )
                )
                with pytest.raises(IntegrityError):
                    await p_sess.flush()
                await p_sess.rollback()

            # 2) 租户库约束检查
            async with (
                factory() as p_sess,
                open_tenant_session(tenant_a.tenant_id, platform_session=p_sess) as t_sess,
            ):
                wf_emp = wf_acc.employee_ids_by_tenant["A"]
                zl_emp = zl_acc.employee_ids_by_tenant["A"]

                # a. 委托给自己 -> 拒绝
                t_sess.add(
                    Delegation(
                        delegator_employee_id=wf_emp,
                        delegatee_employee_id=wf_emp,
                        starts_at=now,
                        ends_at=now + timedelta(hours=1),
                        reason="自委托",
                    )
                )
                with pytest.raises(IntegrityError):
                    await t_sess.flush()
                await t_sess.rollback()

                # b. 结束早于开始 -> 拒绝
                t_sess.add(
                    Delegation(
                        delegator_employee_id=wf_emp,
                        delegatee_employee_id=zl_emp,
                        starts_at=now,
                        ends_at=now,
                        reason="非法时间",
                    )
                )
                with pytest.raises(IntegrityError):
                    await t_sess.flush()
                await t_sess.rollback()

                # c. revoked 无撤销时间 -> 拒绝
                t_sess.add(
                    Delegation(
                        delegator_employee_id=wf_emp,
                        delegatee_employee_id=zl_emp,
                        starts_at=now,
                        ends_at=now + timedelta(hours=2),
                        reason="撤销缺时间",
                        status=DelegationStatus.REVOKED.value,
                        revoked_at=None,
                    )
                )
                with pytest.raises(IntegrityError):
                    await t_sess.flush()
                await t_sess.rollback()

                # d. tenant_archive 缺 approval_id -> 拒绝
                t_sess.add(
                    ExportJob(
                        source_key="users.employees",
                        scope=ExportScope.TENANT_ARCHIVE.value,
                        initiator_account_id=wf_acc.account_id,
                        initiator_employee_id=wf_emp,
                        status=ExportJobStatus.QUEUED.value,
                        approval_id=None,
                        max_downloads=1,
                    )
                )
                with pytest.raises(IntegrityError):
                    await t_sess.flush()
                await t_sess.rollback()

                # e. sod_rules 字典序违规 -> 拒绝
                t_sess.add(
                    SodRule(
                        name="倒序互斥",
                        permission_code_a=USER_EMPLOYEE_EXPORT,
                        permission_code_b=USER_EMPLOYEE_EDIT,
                    )
                )
                with pytest.raises(IntegrityError):
                    await t_sess.flush()
                await t_sess.rollback()
        finally:
            await engine.dispose()
            await cleanup_golden_sample(sample)

    asyncio.run(_run())


def test_loader_valid_until_cache_live_delegator_check_and_grant_guard(platform_db_url: str) -> None:
    """S3B-P1b：加载器、valid_until 缓存重算、委托人停用即失效（1 次平台查询、不递增版本）与 grant_guard。"""

    async def _run() -> None:
        sample = await build_golden_sample(platform_db_url)
        engine = create_platform_engine(platform_db_url)
        factory = create_platform_session_factory(engine)
        now = datetime(2026, 12, 5, 10, 0, 0, tzinfo=UTC)
        ends_at = now + timedelta(hours=24)
        try:
            tenant_a = sample.tenants["A"]
            wf = sample.accounts["王芳"]
            zl = sample.accounts["赵磊"]
            zm = sample.accounts["张明"]
            wf_emp = wf.employee_ids_by_tenant["A"]
            zl_emp = zl.employee_ids_by_tenant["A"]
            zm_emp = zm.employee_ids_by_tenant["A"]
            sales_1 = tenant_a.departments["sales_1"]
            sales_2 = tenant_a.departments["sales_2"]
            east = tenant_a.departments["east"]
            plan_perms = frozenset({USER_EMPLOYEE_READ, USER_EMPLOYEE_EDIT, USER_EMPLOYEE_EXPORT})

            # 插入王芳 -> 赵磊 24h 委托（east 域）
            async with (
                factory() as p_sess,
                open_tenant_session(tenant_a.tenant_id, platform_session=p_sess) as t_sess,
            ):
                deleg = Delegation(
                    delegator_employee_id=wf_emp,
                    delegatee_employee_id=zl_emp,
                    starts_at=now,
                    ends_at=ends_at,
                    reason="请假委托测试",
                )
                t_sess.add(deleg)
                await t_sess.flush()
                t_sess.add_all(
                    [
                        DelegationPermission(delegation_id=deleg.id, permission_code=USER_EMPLOYEE_READ),
                        DelegationPermission(delegation_id=deleg.id, permission_code=USER_EMPLOYEE_EDIT),
                        DelegationPermission(delegation_id=deleg.id, permission_code=USER_EMPLOYEE_EXPORT),
                        DelegationDepartment(delegation_id=deleg.id, department_id=east),
                    ]
                )
                async with PolicyChangePublisher(platform_engine=engine, cache=None) as publisher:
                    version_before = await bump_policy_version(
                        t_sess, tenant_id=tenant_a.tenant_id, publisher=publisher
                    )
                    await t_sess.commit()

            # 1) 缓存 valid_until 与委托人逐请求 1 查询核验
            cache = GrantsCache(max_entries=100)
            cache.begin_calibration()
            cache.finish_calibration(ready_versions={tenant_a.tenant_id: version_before})
            cache.set_connected(True)

            async with (
                factory() as p_sess,
                open_tenant_session(tenant_a.tenant_id, platform_session=p_sess) as t_sess,
                t_sess.begin(),
            ):
                from sqlalchemy import text

                await t_sess.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
                g1 = await load_tenant_grants(
                    t_sess,
                    tenant_id=tenant_a.tenant_id,
                    employee_id=zl_emp,
                    plan_permissions=plan_perms,
                    cache=cache,
                    now=now + timedelta(hours=1),
                    platform_session=p_sess,
                )
                assert g1.valid_until == ends_at
                assert g1.authorize_record(USER_EMPLOYEE_READ, domain_id=sales_1) is True
                assert g1.field_level(FIELD_EMPLOYEE_PHONE, domain_id=sales_1) is FieldPolicyLevel.PLAIN
                assert cache.stats.stores == 1

                # 命中缓存，且仅触发 1 次平台库查询核验委托人
                query_count = 0

                def _count_sql(*_args: object) -> None:
                    nonlocal query_count
                    query_count += 1

                sync_engine = engine.sync_engine
                event.listen(sync_engine, "before_cursor_execute", _count_sql)
                try:
                    g2 = await load_tenant_grants(
                        t_sess,
                        tenant_id=tenant_a.tenant_id,
                        employee_id=zl_emp,
                        plan_permissions=plan_perms,
                        cache=cache,
                        now=now + timedelta(hours=2),
                        platform_session=p_sess,
                    )
                finally:
                    event.remove(sync_engine, "before_cursor_execute", _count_sql)
                assert query_count == 1
                assert cache.stats.hits == 1
                assert g2.authorize_record(USER_EMPLOYEE_READ, domain_id=sales_1) is True

                # 停用王芳成员关系（不递增租户策略版本），赵磊下一请求立刻丢弃委托层
                wf_mem = (
                    await p_sess.execute(
                        select(TenantMembership).where(
                            TenantMembership.tenant_id == tenant_a.tenant_id,
                            TenantMembership.account_id == wf.account_id,
                        )
                    )
                ).scalar_one()
                wf_mem.status = TenantMembershipStatus.DISABLED
                await p_sess.commit()

                g3 = await load_tenant_grants(
                    t_sess,
                    tenant_id=tenant_a.tenant_id,
                    employee_id=zl_emp,
                    plan_permissions=plan_perms,
                    cache=cache,
                    now=now + timedelta(hours=3),
                    platform_session=p_sess,
                )
                assert g3.authorize_record(USER_EMPLOYEE_READ, domain_id=sales_1) is False
                assert g3.authorize_record(USER_EMPLOYEE_READ, domain_id=sales_2) is True
                pv_now = (await t_sess.execute(select(PolicyVersion.version).where(PolicyVersion.id == 1))).scalar_one()
                assert pv_now == version_before

                # 推过 valid_until -> 缓存失效重算（misses + 1）
                misses_before = cache.stats.misses
                g4 = await load_tenant_grants(
                    t_sess,
                    tenant_id=tenant_a.tenant_id,
                    employee_id=zl_emp,
                    plan_permissions=plan_perms,
                    cache=cache,
                    now=ends_at,
                    platform_session=p_sess,
                )
                assert cache.stats.misses == misses_before + 1
                assert g4.authorize_record(USER_EMPLOYEE_READ, domain_id=sales_1) is False

                # 恢复王芳成员状态以便测试 grant_guard
                wf_mem.status = TenantMembershipStatus.ACTIVE
                await p_sess.commit()

            # 2) grant_guard：越权拦截与职责分离校验 + grant.denied 同事务落库
            async with (
                factory() as p_sess,
                open_tenant_session(tenant_a.tenant_id, platform_session=p_sess) as t_sess,
            ):
                zm_ctx = await build_cli_tenant_context(
                    p_sess,
                    t_sess,
                    tenant_id=tenant_a.tenant_id,
                    actor_account_id=zm.account_id,
                )
                # 张明在 sales_2 只有 staff（仅 read + mask），尝试授予 edit -> GRANT_EXCEEDS_OPERATOR
                with pytest.raises(AppError) as exc_exceed:
                    await ensure_within_operator(
                        zm_ctx,
                        t_sess,
                        ProposedGrant(
                            permission_codes=frozenset({USER_EMPLOYEE_EDIT}),
                            covered_department_ids=frozenset({sales_2}),
                        ),
                        platform_session=p_sess,
                        now=now,
                    )
                assert exc_exceed.value.code is ErrorCode.GRANT_EXCEEDS_OPERATOR
                assert exc_exceed.value.detail == {
                    "permission_code": USER_EMPLOYEE_EDIT,
                    "department_id": str(sales_2),
                }

                # 职责分离：新建互斥规则（edit x export），赵磊因委托层同时持有 -> SOD_CONFLICT；tenant_admin 豁免
                sod = SodRule(
                    name="编辑导出互斥",
                    permission_code_a=USER_EMPLOYEE_EDIT,
                    permission_code_b=USER_EMPLOYEE_EXPORT,
                )
                t_sess.add(sod)
                await t_sess.flush()
                with pytest.raises(AppError) as exc_sod:
                    await ensure_separation_of_duties(
                        t_sess,
                        affected_employee_ids=(zl_emp,),
                        plan_permissions=plan_perms,
                        actor_ctx=zm_ctx,
                        platform_session=p_sess,
                        now=now + timedelta(hours=1),
                    )
                assert exc_sod.value.code is ErrorCode.SOD_CONFLICT
                assert exc_sod.value.detail is not None
                emp_list = exc_sod.value.detail["employee_ids"]
                assert isinstance(emp_list, list)
                assert str(zl_emp) in emp_list

                # 验证 grant.denied 审计已同事务落库
                denied_events = (
                    (
                        await t_sess.execute(
                            select(TenantAuditEvent).where(
                                TenantAuditEvent.action == TenantAuditAction.GRANT_DENIED.value
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                assert len(denied_events) >= 2

                # 校验 tenant_admin 豁免职责分离
                admin_emp_id = (
                    await t_sess.execute(
                        select(EmployeeRoleAssignment.employee_id)
                        .where(EmployeeRoleAssignment.employee_id.notin_([zm_emp, zl_emp, wf_emp]))
                        .limit(1)
                    )
                ).scalar_one_or_none()
                assert admin_emp_id is not None
                await ensure_separation_of_duties(
                    t_sess,
                    affected_employee_ids=(admin_emp_id,),
                    plan_permissions=plan_perms,
                    change=PendingAuthChange(
                        add_direct_grants=(
                            DirectGrantInput(
                                grant_id=uuid4(),
                                employee_id=admin_emp_id,
                                department_id=sales_1,
                                grant_type=DirectGrantType.PERMISSION,
                                permission_code=USER_EMPLOYEE_EDIT,
                            ),
                        )
                    ),
                    now=now,
                )
                # 校验 RoleAssignment 正常通过无冲突
                await ensure_separation_of_duties(
                    t_sess,
                    affected_employee_ids=(zl_emp,),
                    plan_permissions=plan_perms,
                    change=PendingAuthChange(
                        add_role_assignments=(RoleAssignment(zl_emp, tenant_a.roles["staff"], sales_1),)
                    ),
                    now=ends_at,
                )
        finally:
            await engine.dispose()
            await cleanup_golden_sample(sample)

    asyncio.run(_run())


def test_support_session_guard_boundary_and_request_audit(
    platform_db_url: str,
    test_settings: Settings,
) -> None:
    """S3B-P1b：排障会话访问只读接口受字段上限与部门范围约束、写接口被拒、到期返回 support_access_ended、每次写审计。"""
    sample = asyncio.run(build_golden_sample(platform_db_url))
    clock_state = {"now": datetime(2026, 12, 5, 10, 0, 0, tzinfo=UTC)}
    app = create_app(settings=test_settings)
    app.dependency_overrides[get_clock] = lambda: lambda: clock_state["now"]

    async def _setup_support_grant() -> tuple[UUID, UUID, str]:
        engine = create_platform_engine(platform_db_url)
        factory = create_platform_session_factory(engine)
        try:
            async with factory() as p_sess:
                # 找本次黄金样表创建的可用平台管理员（避免共享库中其他用例的管理员干扰）
                p_admin_row = (
                    await p_sess.execute(
                        select(PlatformAccount)
                        .join(PlatformAdmin, PlatformAdmin.account_id == PlatformAccount.id)
                        .where(
                            PlatformAdmin.status == PlatformAdminStatus.ENABLED,
                            PlatformAccount.username.like("golden_op_%"),
                        )
                        .order_by(PlatformAccount.created_at.desc())
                        .limit(1)
                    )
                ).scalar_one()
                tenant_a = sample.tenants["A"]
                wf = sample.accounts["王芳"]
                grant = SupportAccessGrant(
                    tenant_id=tenant_a.tenant_id,
                    platform_admin_account_id=p_admin_row.id,
                    grantor_account_id=wf.account_id,
                    grantor_employee_id=wf.employee_ids_by_tenant["A"],
                    permission_codes=[USER_EMPLOYEE_READ],
                    department_ids=[tenant_a.departments["sales_1"]],
                    max_field_level=SupportMaxFieldLevel.MASK.value,
                    reason="排障只读核查",
                    created_at=clock_state["now"],
                    expires_at=clock_state["now"] + timedelta(minutes=5),
                )
                p_sess.add(grant)
                await p_sess.commit()
                return grant.id, p_admin_row.id, p_admin_row.username
        finally:
            await engine.dispose()

    async def _bind_session_to_support(account_id: UUID, grant_id: UUID) -> None:
        engine = create_platform_engine(platform_db_url)
        factory = create_platform_session_factory(engine)
        try:
            async with factory() as p_sess:
                sess = (
                    await p_sess.execute(
                        select(ServerSession)
                        .where(ServerSession.account_id == account_id, ServerSession.status == SessionStatus.ACTIVE)
                        .order_by(ServerSession.created_at.desc())
                        .limit(1)
                    )
                ).scalar_one()
                sess.session_type = SessionType.TENANT
                sess.current_tenant_id = sample.tenants["A"].tenant_id
                sess.support_grant_id = grant_id
                await p_sess.commit()
        finally:
            await engine.dispose()

    async def _read_support_audit_rows() -> list[TenantAuditEvent]:
        engine = create_platform_engine(platform_db_url)
        factory = create_platform_session_factory(engine)
        try:
            async with (
                factory() as p_sess,
                open_tenant_session(sample.tenants["A"].tenant_id, platform_session=p_sess) as t_sess,
            ):
                return list(
                    (
                        await t_sess.execute(
                            select(TenantAuditEvent)
                            .where(TenantAuditEvent.action == TenantAuditAction.SUPPORT_ACCESS_REQUEST.value)
                            .order_by(TenantAuditEvent.occurred_at.asc())
                        )
                    )
                    .scalars()
                    .all()
                )
        finally:
            await engine.dispose()

    try:
        grant_id, p_admin_id, p_admin_username = asyncio.run(_setup_support_grant())
        with TestClient(app, base_url="https://testserver") as client:
            login_resp = client.post(
                "/api/v1/session/login",
                json={"login": p_admin_username, "password": GOLDEN_ACCOUNT_PASSWORD},
            )
            assert login_resp.status_code == 200
            token = login_resp.json()["access_token"]
            asyncio.run(_bind_session_to_support(p_admin_id, grant_id))

            headers = {"Authorization": f"Bearer {token}"}
            # 1) 只读接口成功：只返回 sales_1 范围内员工（R1），且手机号被 max_field_level=mask 封顶
            resp_list = client.get("/api/v1/tenant/users/employees", headers=headers)
            assert resp_list.status_code == 200
            items = resp_list.json()["items"]
            by_no = {item["employee_no"]: item for item in items}
            assert "R1" in by_no
            assert "R2" not in by_no
            assert by_no["R1"]["phone"] == "138****8001"

            # 2) 写接口被拒（PERMISSION_DENIED）
            resp_write = client.post(
                "/api/v1/tenant/org/departments",
                headers=headers,
                json={"name": "排障禁写", "parent_id": str(sample.tenants["A"].departments["root"])},
            )
            assert resp_write.status_code == 403
            assert resp_write.json()["code"] == ErrorCode.PERMISSION_DENIED

            # 3) 校验两次请求均写入了 support_access.request 审计，执行者为平台管理员账号且 actor_employee_id 为空
            audit_rows = asyncio.run(_read_support_audit_rows())
            assert len(audit_rows) == 2
            assert all(row.actor_account_id == p_admin_id and row.actor_employee_id is None for row in audit_rows)
            assert all(row.detail.get("support_grant_id") == str(grant_id) for row in audit_rows)
            assert audit_rows[0].outcome == "allowed"
            assert audit_rows[1].outcome == "denied"

            # 4) 时钟推过到期时间 -> 下一请求立即被拒 TENANT_UNAVAILABLE (support_access_ended)
            clock_state["now"] = clock_state["now"] + timedelta(minutes=5)
            resp_expired = client.get("/api/v1/tenant/users/employees", headers=headers)
            assert resp_expired.status_code == 403
            assert resp_expired.json()["code"] == ErrorCode.TENANT_UNAVAILABLE
            assert resp_expired.json()["detail"] == {"reason": "support_access_ended"}
    finally:
        asyncio.run(cleanup_golden_sample(sample))
