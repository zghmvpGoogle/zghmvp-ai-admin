"""个人端点在排障会话下零泄漏、局部部门范围对系统任务的可见性、排障授权行缺失与成员停用的快速失败。

模块级夹具在黄金样本上准备：
- 张明升级为平台管理员（双重身份），在租户 A 有个人任务与 AI 会话；
- 授权人（租户初始管理员）有个人通知；
- 仅 root 本部门、仅 sales_2 两个任务查看员，以及 SYSTEM 员工 / sales_2 员工发起的任务；
- 李华有一条个人任务，供“停用成员”用例独占使用；
- 仅限 sales_2 的排障授权与张明的排障会话。
"""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.authorization import SupportGrantSpec, TenantContext, TenantGrants, refresh_tenant_grants
from app.auth.field_policy import FieldPolicyLevel
from app.auth.permission_engine import build_support_subject_grants
from app.auth.permissions import TASK_ITEM_READ, USER_EMPLOYEE_READ
from app.auth.policy_loader import load_raw_grants
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import generate_encryption_key
from app.core.security import hash_password
from app.core.settings import AppEnv, FileDeliveryMode, Settings
from app.core.task_types import TaskStatus, TaskVisibility
from app.db.ai_enums import AiScene
from app.db.platform.accounts import PlatformAccount, PlatformAccountStatus, PlatformAdmin, PlatformAdminStatus
from app.db.platform.auth_sessions import ServerSession
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.platform.support_access import SupportAccessGrant
from app.db.platform.task_dispatches import TaskDispatch
from app.db.platform.tenants import TenantMembership, TenantMembershipStatus
from app.db.tenant.ai import AiConversation
from app.db.tenant.employees import Employee, EmployeeType
from app.db.tenant.notifications import Notification
from app.db.tenant.rbac import EmployeeRoleAssignment, Role, RolePermission, TenantDataScopeType
from app.main import create_app
from app.modules.ai import service as ai_service
from app.tasks.app import import_task_modules
from app.tenancy import TenantEnginePool, dispose_all_tenant_engines, open_tenant_session
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import (
    GOLDEN_ACCOUNT_PASSWORD,
    GoldenAccountSample,
    GoldenTenantSample,
    build_golden_sample,
    cleanup_golden_sample,
)


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _login_tenant(client: TestClient, *, username: str, tenant_id: UUID) -> str:
    client.cookies.clear()
    r_login = client.post("/api/v1/session/login", json={"login": username, "password": GOLDEN_ACCOUNT_PASSWORD})
    assert r_login.status_code == 200, r_login.text
    r_enter = client.post(
        "/api/v1/session/tenant",
        headers=_auth(str(r_login.json()["access_token"])),
        json={"tenant_id": str(tenant_id)},
    )
    assert r_enter.status_code == 200, r_enter.text
    return str(r_enter.json()["access_token"])


def _create_support_grant(
    client: TestClient, admin_tok: str, *, platform_admin_account_id: UUID, sales_2: UUID
) -> UUID:
    r_grant = client.post(
        "/api/v1/tenant/support-access",
        headers=_auth(admin_tok),
        json={
            "platform_admin_account_id": str(platform_admin_account_id),
            "permission_codes": [USER_EMPLOYEE_READ, TASK_ITEM_READ],
            "department_ids": [str(sales_2)],
            "max_field_level": "mask",
            "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            "reason": "排障个人端点与任务范围边界验证",
        },
    )
    assert r_grant.status_code == 201, r_grant.text
    return UUID(str(r_grant.json()["grant_id"]))


@dataclass(frozen=True, slots=True)
class _World:
    db_url: str
    client: TestClient
    tenant_a: GoldenTenantSample
    zhang: GoldenAccountSample
    li_hua: GoldenAccountSample
    admin_tok: str
    root_tok: str
    s2_tok: str
    sup_tok: str
    admin_emp_id: UUID
    sys_task_bop: UUID
    s2_task_bop: UUID
    zhang_task_bop: UUID
    li_hua_task_bop: UUID
    zhang_conv_id: UUID


@dataclass(frozen=True, slots=True)
class _SeedIds:
    admin_emp_id: UUID
    sys_task_bop: UUID
    s2_task_bop: UUID
    zhang_task_bop: UUID
    li_hua_task_bop: UUID
    zhang_conv_id: UUID


def _personal_task(
    tenant_id: UUID, *, bop: UUID, title: str, account_id: UUID | None, employee_id: UUID
) -> TaskDispatch:
    return TaskDispatch(
        tenant_id=tenant_id,
        business_op_id=bop,
        task_name="exports.generate",
        kind="exports.generate",
        title=title,
        status=TaskStatus.SUCCEEDED.value,
        visibility=TaskVisibility.LISTED.value,
        initiator_account_id=account_id,
        initiator_employee_id=employee_id,
        finished_at=datetime.now(UTC),
    )


async def _seed(
    db_url: str,
    tenant_a: GoldenTenantSample,
    *,
    zhang: GoldenAccountSample,
    li_hua: GoldenAccountSample,
    root_only_user: str,
    sales2_only_user: str,
) -> _SeedIds:
    engine = create_platform_engine(db_url)
    factory = create_platform_session_factory(engine)
    pool = TenantEnginePool()
    now = datetime.now(UTC)
    zhang_emp_id = zhang.employee_ids_by_tenant["A"]
    try:
        root_acc_id, s2_acc_id = uuid4(), uuid4()
        async with factory() as p_sess, p_sess.begin():
            p_sess.add(PlatformAdmin(account_id=zhang.account_id, status=PlatformAdminStatus.ENABLED))
            p_sess.add_all(
                [
                    PlatformAccount(
                        id=acc_id,
                        username=uname,
                        display_name=display,
                        email=f"{uname}@example.com",
                        password_hash=hash_password(GOLDEN_ACCOUNT_PASSWORD),
                        status=PlatformAccountStatus.ACTIVE,
                        password_change_required=False,
                    )
                    for acc_id, uname, display in (
                        (root_acc_id, root_only_user, "仅总部本部门角色员"),
                        (s2_acc_id, sales2_only_user, "销售二部观察员"),
                    )
                ]
            )
            await p_sess.flush()
            p_sess.add_all(
                [
                    TenantMembership(
                        account_id=acc_id, tenant_id=tenant_a.tenant_id, status=TenantMembershipStatus.ACTIVE
                    )
                    for acc_id in (root_acc_id, s2_acc_id)
                ]
            )

        zhang_conv_id = uuid4()
        async with (
            factory() as p_sess,
            open_tenant_session(tenant_a.tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
            t_sess.begin(),
        ):
            sys_emp_id = (
                await t_sess.execute(select(Employee.id).where(Employee.employee_type == EmployeeType.SYSTEM.value))
            ).scalar_one()
            admin_emp_id = (
                await t_sess.execute(
                    select(Employee.id).where(Employee.account_id == tenant_a.initial_admin_account_id)
                )
            ).scalar_one()

            # “仅本部门（DEPARTMENT）”角色：挂在 root 上时 covers_all_departments=False 但范围含 root
            dept_only_role = Role(
                id=uuid4(),
                code=f"dept_only_task_{uuid4().hex[:6]}",
                name="仅当前部门任务查看员",
                data_scope_type=TenantDataScopeType.DEPARTMENT.value,
                is_builtin=False,
            )
            t_sess.add(dept_only_role)
            await t_sess.flush()
            t_sess.add(RolePermission(role_id=dept_only_role.id, permission_code=TASK_ITEM_READ))

            root_emp = Employee(
                id=uuid4(),
                account_id=root_acc_id,
                employee_no=f"ER{uuid4().hex[:4]}",
                display_name="总部专员",
                employee_type=EmployeeType.MEMBER.value,
                primary_department_id=tenant_a.departments["root"],
            )
            s2_emp = Employee(
                id=uuid4(),
                account_id=s2_acc_id,
                employee_no=f"ES{uuid4().hex[:4]}",
                display_name="二部专员",
                employee_type=EmployeeType.MEMBER.value,
                primary_department_id=tenant_a.departments["sales_2"],
            )
            t_sess.add_all([root_emp, s2_emp])
            await t_sess.flush()
            t_sess.add_all(
                [
                    EmployeeRoleAssignment(
                        employee_id=root_emp.id, role_id=dept_only_role.id, department_id=tenant_a.departments["root"]
                    ),
                    EmployeeRoleAssignment(
                        employee_id=s2_emp.id, role_id=dept_only_role.id, department_id=tenant_a.departments["sales_2"]
                    ),
                ]
            )
            # 授权人的个人通知与张明的个人 AI 会话：排障会话不得看到
            t_sess.add(
                Notification(
                    id=uuid4(),
                    recipient_employee_id=admin_emp_id,
                    recipient_account_id=tenant_a.initial_admin_account_id,
                    level="important",
                    template_code="task.succeeded",
                    title="授权人个人私密通知",
                    body="绝不可在排障会话暴露",
                    dedupe_key=f"support-personal-{uuid4().hex[:8]}",
                    created_at=now,
                )
            )
            t_sess.add(
                AiConversation(
                    scene=AiScene.ASSISTANT_CHAT,
                    id=zhang_conv_id,
                    account_id=zhang.account_id,
                    employee_id=zhang_emp_id,
                    title="张明个人历史对话",
                    created_at=now,
                    last_message_at=now,
                )
            )
            s2_emp_id = s2_emp.id

        ids = _SeedIds(
            admin_emp_id=admin_emp_id,
            sys_task_bop=uuid4(),
            s2_task_bop=uuid4(),
            zhang_task_bop=uuid4(),
            li_hua_task_bop=uuid4(),
            zhang_conv_id=zhang_conv_id,
        )
        async with factory() as p_sess, p_sess.begin():
            tid = tenant_a.tenant_id
            p_sess.add_all(
                [
                    _personal_task(
                        tid,
                        bop=ids.sys_task_bop,
                        title="系统员工发起的归档任务",
                        account_id=None,
                        employee_id=sys_emp_id,
                    ),
                    _personal_task(
                        tid,
                        bop=ids.s2_task_bop,
                        title="销售二部员工导出任务",
                        account_id=s2_acc_id,
                        employee_id=s2_emp_id,
                    ),
                    _personal_task(
                        tid,
                        bop=ids.zhang_task_bop,
                        title="张明个人导出任务",
                        account_id=zhang.account_id,
                        employee_id=zhang_emp_id,
                    ),
                    _personal_task(
                        tid,
                        bop=ids.li_hua_task_bop,
                        title="李华个人导出任务",
                        account_id=li_hua.account_id,
                        employee_id=li_hua.employee_ids_by_tenant["A"],
                    ),
                ]
            )
        return ids
    finally:
        await pool.dispose_all()
        await engine.dispose()


@pytest.fixture(scope="module")
def w(platform_admin_url: str, tmp_path_factory: pytest.TempPathFactory) -> Iterator[_World]:
    import_task_modules()
    storage_root = tmp_path_factory.mktemp("support-personal-storage").resolve()
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        sample = asyncio.run(build_golden_sample(db_url))
        tenant_a = sample.tenants["A"]
        zhang, li_hua = sample.accounts["张明"], sample.accounts["李华"]
        root_only_user = f"root_only_{uuid4().hex[:6]}"
        sales2_only_user = f"s2_only_{uuid4().hex[:6]}"
        try:
            ids = asyncio.run(
                _seed(
                    db_url,
                    tenant_a,
                    zhang=zhang,
                    li_hua=li_hua,
                    root_only_user=root_only_user,
                    sales2_only_user=sales2_only_user,
                )
            )
            settings = Settings(
                app_env=AppEnv.TEST,
                platform_database_url=SecretStr(db_url),
                token_signing_key=SecretStr(secrets.token_hex(32)),
                file_storage_root=storage_root,
                file_delivery_mode=FileDeliveryMode.DIRECT,
                config_encryption_key=SecretStr(generate_encryption_key()),
            )
            with TestClient(create_app(settings=settings), base_url="https://testserver") as client:
                admin_tok = _login_tenant(
                    client, username=tenant_a.initial_admin_username, tenant_id=tenant_a.tenant_id
                )
                root_tok = _login_tenant(client, username=root_only_user, tenant_id=tenant_a.tenant_id)
                s2_tok = _login_tenant(client, username=sales2_only_user, tenant_id=tenant_a.tenant_id)
                grant_id = _create_support_grant(
                    client,
                    admin_tok,
                    platform_admin_account_id=zhang.account_id,
                    sales_2=tenant_a.departments["sales_2"],
                )
                client.cookies.clear()
                r_login = client.post(
                    "/api/v1/session/login", json={"login": zhang.username, "password": GOLDEN_ACCOUNT_PASSWORD}
                )
                assert r_login.status_code == 200, r_login.text
                r_sup = client.post(
                    "/api/v1/session/support",
                    headers=_auth(str(r_login.json()["access_token"])),
                    json={"grant_id": str(grant_id)},
                )
                assert r_sup.status_code == 200, r_sup.text
                yield _World(
                    db_url=db_url,
                    client=client,
                    tenant_a=tenant_a,
                    zhang=zhang,
                    li_hua=li_hua,
                    admin_tok=admin_tok,
                    root_tok=root_tok,
                    s2_tok=s2_tok,
                    sup_tok=str(r_sup.json()["access_token"]),
                    admin_emp_id=ids.admin_emp_id,
                    sys_task_bop=ids.sys_task_bop,
                    s2_task_bop=ids.s2_task_bop,
                    zhang_task_bop=ids.zhang_task_bop,
                    li_hua_task_bop=ids.li_hua_task_bop,
                    zhang_conv_id=ids.zhang_conv_id,
                )
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


async def _build_support_ctx(w: _World, t_sess: AsyncSession, *, grant_id: UUID) -> TenantContext:
    """以授权人员工身份、仅限 sales_2 只读的排障上下文（平台管理员为张明）。"""
    now = datetime.now(UTC)
    loaded = await load_raw_grants(t_sess, employee_id=w.admin_emp_id, now=now, include_delegations=False)
    spec = SupportGrantSpec(
        grant_id=grant_id,
        grantor_employee_id=w.admin_emp_id,
        platform_admin_account_id=w.zhang.account_id,
        permission_codes=frozenset({USER_EMPLOYEE_READ}),
        department_ids=frozenset({w.tenant_a.departments["sales_2"]}),
        max_field_level=FieldPolicyLevel.MASK,
        expires_at=now + timedelta(hours=1),
    )
    plan_perms = frozenset({USER_EMPLOYEE_READ, TASK_ITEM_READ})
    raw = build_support_subject_grants(
        loaded.raw,
        support_grant_id=spec.grant_id,
        departments=loaded.departments,
        allowed_permission_codes=spec.permission_codes,
        scope_department_ids=spec.department_ids,
        max_field_level=spec.max_field_level,
        expires_at=spec.expires_at,
        plan_permissions=plan_perms,
    )
    return TenantContext(
        tenant_id=w.tenant_a.tenant_id,
        tenant_code=w.tenant_a.code,
        tenant_name=w.tenant_a.name,
        account_id=w.zhang.account_id,
        employee_id=w.admin_emp_id,
        session_id=uuid4(),
        session_version=1,
        plan_permissions=plan_perms,
        request_id="req-support-personal",
        grants=TenantGrants(raw=raw, plan_permissions=plan_perms, policy_version=loaded.policy_version),
        support_grant_id=grant_id,
        support_spec=spec,
    )


# ── 局部部门范围对 SYSTEM 员工发起任务的可见性 ──


def test_department_scope_containing_root_sees_system_initiated_tasks_but_not_sub_department_tasks(w: _World) -> None:
    r_tasks = w.client.get("/api/v1/tenant/tasks", headers=_auth(w.root_tok))
    assert r_tasks.status_code == 200, r_tasks.text
    task_ids = {item["task_id"] for item in r_tasks.json()["items"]}
    assert str(w.sys_task_bop) in task_ids
    assert str(w.s2_task_bop) not in task_ids


def test_sub_department_scope_sees_own_department_tasks_but_not_system_initiated_tasks(w: _World) -> None:
    r_tasks = w.client.get("/api/v1/tenant/tasks", headers=_auth(w.s2_tok))
    assert r_tasks.status_code == 200, r_tasks.text
    task_ids = {item["task_id"] for item in r_tasks.json()["items"]}
    assert str(w.s2_task_bop) in task_ids
    assert str(w.sys_task_bop) not in task_ids


# ── 排障会话下个人端点零泄漏 ──


def test_tenant_member_sees_own_personal_task_in_my_tasks(w: _World) -> None:
    """正向对照：张明以普通租户成员登录时 /me/tasks 可见本人任务。"""
    member_tok = _login_tenant(w.client, username=w.zhang.username, tenant_id=w.tenant_a.tenant_id)
    r_tasks = w.client.get("/api/v1/me/tasks", headers=_auth(member_tok))
    assert r_tasks.status_code == 200, r_tasks.text
    assert any(item["task_id"] == str(w.zhang_task_bop) for item in r_tasks.json()["items"])


def test_support_session_my_tasks_never_returns_personal_tasks_of_admin_or_grantor(w: _World) -> None:
    r_list = w.client.get("/api/v1/me/tasks", headers=_auth(w.sup_tok))
    assert r_list.status_code == 200, r_list.text
    assert r_list.json()["items"] == []
    assert r_list.json()["total"] == 0

    r_detail = w.client.get(f"/api/v1/me/tasks/{w.zhang_task_bop}", headers=_auth(w.sup_tok))
    assert r_detail.status_code == 404


def test_support_session_my_notifications_never_leak_grantor_personal_notifications(w: _World) -> None:
    r_list = w.client.get("/api/v1/me/notifications", headers=_auth(w.sup_tok))
    assert r_list.status_code == 200, r_list.text
    assert r_list.json()["items"] == []

    r_summary = w.client.get("/api/v1/me/notifications/summary", headers=_auth(w.sup_tok))
    assert r_summary.status_code == 200, r_summary.text
    assert r_summary.json()["unread_count"] == 0


def test_support_session_user_filter_options_offer_only_granted_departments(w: _World) -> None:
    """授权人本人主部门 root 不可选，只有排障域 sales_2 可选。"""
    r_opts = w.client.get("/api/v1/tenant/users/filter-options", headers=_auth(w.sup_tok))
    assert r_opts.status_code == 200, r_opts.text

    def _selectable(nodes: list[dict[str, object]]) -> set[str]:
        found: set[str] = set()
        for node in nodes:
            if node.get("selectable") is True:
                found.add(str(node["department_id"]))
            children = node.get("children")
            if isinstance(children, list):
                found |= _selectable(children)
        return found

    assert _selectable(r_opts.json()["departments"]) == {str(w.tenant_a.departments["sales_2"])}


def test_support_session_ai_conversation_service_rejects_list_and_detail(w: _World) -> None:
    async def _check() -> None:
        engine = create_platform_engine(w.db_url)
        factory = create_platform_session_factory(engine)
        pool = TenantEnginePool()
        try:
            async with (
                factory() as p_sess,
                open_tenant_session(w.tenant_a.tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
                t_sess.begin(),
            ):
                await t_sess.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
                sup_ctx = await _build_support_ctx(w, t_sess, grant_id=uuid4())
                with pytest.raises(AppError) as exc_list:
                    await ai_service.list_ai_conversations(t_sess, ctx=sup_ctx)
                assert exc_list.value.code is ErrorCode.PERMISSION_DENIED
                with pytest.raises(AppError) as analysis:
                    await ai_service.list_ai_conversations(t_sess, ctx=sup_ctx, scene=AiScene.ANALYSIS_CHAT)
                assert analysis.value.code is ErrorCode.PERMISSION_DENIED
                with pytest.raises(AppError) as exc_get:
                    await ai_service.get_ai_conversation(t_sess, ctx=sup_ctx, conversation_id=w.zhang_conv_id)
                assert exc_get.value.code is ErrorCode.PERMISSION_DENIED
        finally:
            await pool.dispose_all()
            await engine.dispose()

    asyncio.run(_check())


# ── 快速失败：排障授权行缺失、成员停用 ──


def test_refresh_tenant_grants_fails_fast_when_support_grant_row_is_missing(w: _World) -> None:
    grant_id = _create_support_grant(
        w.client,
        w.admin_tok,
        platform_admin_account_id=w.zhang.account_id,
        sales_2=w.tenant_a.departments["sales_2"],
    )

    async def _check() -> None:
        engine = create_platform_engine(w.db_url)
        factory = create_platform_session_factory(engine)
        pool = TenantEnginePool()
        try:
            async with factory() as p_sess, p_sess.begin():
                await p_sess.execute(
                    update(ServerSession)
                    .where(ServerSession.support_grant_id == grant_id)
                    .values(support_grant_id=None)
                )
                await p_sess.execute(delete(SupportAccessGrant).where(SupportAccessGrant.id == grant_id))
            async with (
                factory() as p_sess,
                open_tenant_session(w.tenant_a.tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
            ):
                sup_ctx = await _build_support_ctx(w, t_sess, grant_id=grant_id)
                with pytest.raises(AppError) as exc_info:
                    await refresh_tenant_grants(sup_ctx, t_sess, platform_session=p_sess, now=datetime.now(UTC))
                assert exc_info.value.code is ErrorCode.TENANT_UNAVAILABLE
                assert exc_info.value.detail == {"reason": "support_access_ended"}
        finally:
            await pool.dispose_all()
            await engine.dispose()

    asyncio.run(_check())


def test_my_tasks_rejects_live_token_after_membership_disabled(w: _World) -> None:
    """停用李华的成员资格后，未过期的旧令牌访问 /me/tasks 与 /me/tasks/{id} 立即 403 membership_disabled。"""
    li_tok = _login_tenant(w.client, username=w.li_hua.username, tenant_id=w.tenant_a.tenant_id)
    r_before = w.client.get(f"/api/v1/me/tasks/{w.li_hua_task_bop}", headers=_auth(li_tok))
    assert r_before.status_code == 200, r_before.text

    async def _disable() -> None:
        engine = create_platform_engine(w.db_url)
        factory = create_platform_session_factory(engine)
        try:
            async with factory() as p_sess, p_sess.begin():
                await p_sess.execute(
                    update(TenantMembership)
                    .where(
                        TenantMembership.tenant_id == w.tenant_a.tenant_id,
                        TenantMembership.account_id == w.li_hua.account_id,
                    )
                    .values(status=TenantMembershipStatus.DISABLED)
                )
        finally:
            await engine.dispose()

    asyncio.run(_disable())
    for path in ("/api/v1/me/tasks", f"/api/v1/me/tasks/{w.li_hua_task_bop}"):
        resp = w.client.get(path, headers=_auth(li_tok))
        assert resp.status_code == 403, f"{path}: {resp.text}"
        assert resp.json()["code"] == ErrorCode.TENANT_UNAVAILABLE.value
        assert resp.json()["detail"]["reason"] == "membership_disabled"
