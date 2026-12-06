"""S5B-P5 API 测试：S3B 高危审批创建与决定通知渲染、去重幂等、approvals.detail 跳转目标与会话显示配置上限。"""

import asyncio
import secrets
from pathlib import Path
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select

from app.core.errors import ErrorCode
from app.core.secret_box import generate_encryption_key
from app.core.security import hash_password
from app.core.settings import AppEnv, FileDeliveryMode, Settings
from app.db.platform.accounts import PlatformAccount, PlatformAdmin, PlatformAdminStatus
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.tenant.departments import Department
from app.db.tenant.rbac import EmployeeRoleAssignment, Role
from app.main import create_app
from app.notifications import (
    AccountRecipient,
    LinkTarget,
    NotificationLink,
    TemplateCode,
    notify_platform,
)
from app.tenancy import TenantEnginePool, dispose_all_tenant_engines, open_tenant_session
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import (
    GOLDEN_ACCOUNT_PASSWORD,
    build_golden_sample,
    cleanup_golden_sample,
)


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _build_settings(db_url: str, storage_root: Path) -> Settings:
    return Settings(
        app_env=AppEnv.TEST,
        platform_database_url=SecretStr(db_url),
        token_signing_key=SecretStr(secrets.token_hex(32)),
        file_storage_root=storage_root,
        file_delivery_mode=FileDeliveryMode.DIRECT,
        config_encryption_key=SecretStr(generate_encryption_key()),
    )


def _login_platform(client: TestClient, *, username: str, password: str) -> str:
    client.cookies.clear()
    r1 = client.post("/api/v1/session/login", json={"login": username, "password": password})
    assert r1.status_code == 200, r1.text
    r2 = client.post("/api/v1/session/platform", headers=_auth(r1.json()["access_token"]))
    assert r2.status_code == 200, r2.text
    client.cookies.clear()
    return str(r2.json()["access_token"])


def _login_tenant(client: TestClient, *, username: str, password: str, tenant_id: UUID) -> str:
    client.cookies.clear()
    r1 = client.post("/api/v1/session/login", json={"login": username, "password": password})
    assert r1.status_code == 200, r1.text
    r2 = client.post(
        "/api/v1/session/tenant",
        headers=_auth(r1.json()["access_token"]),
        json={"tenant_id": str(tenant_id)},
    )
    assert r2.status_code == 200, r2.text
    client.cookies.clear()
    return str(r2.json()["access_token"])


async def _seed_platform_accounts(db_url: str, *, password: str) -> tuple[UUID, str, UUID, str, UUID]:
    engine = create_platform_engine(db_url)
    factory = create_platform_session_factory(engine)
    try:
        async with factory() as sess, sess.begin():
            admin_a = (
                await sess.execute(
                    select(PlatformAccount)
                    .join(PlatformAdmin, PlatformAdmin.account_id == PlatformAccount.id)
                    .where(PlatformAdmin.status == PlatformAdminStatus.ENABLED)
                    .order_by(PlatformAccount.id.asc())
                    .limit(1)
                )
            ).scalar_one()

            admin_b_id = uuid4()
            admin_b_username = f"plat_b_{admin_b_id.hex[:6]}"
            sess.add(
                PlatformAccount(
                    id=admin_b_id,
                    username=admin_b_username,
                    display_name="第二平台复核员",
                    email=f"{admin_b_username}@example.com",
                    password_hash=hash_password(password),
                    password_change_required=False,
                )
            )
            await sess.flush()
            sess.add(PlatformAdmin(account_id=admin_b_id, status=PlatformAdminStatus.ENABLED))

            target_id = uuid4()
            target_username = f"target_acc_{target_id.hex[:6]}"
            sess.add(
                PlatformAccount(
                    id=target_id,
                    username=target_username,
                    display_name="待封禁目标账号",
                    email=f"{target_username}@example.com",
                    password_hash=hash_password(password),
                    password_change_required=False,
                )
            )
            return admin_a.id, admin_a.username, admin_b_id, admin_b_username, target_id
    finally:
        await engine.dispose()


async def _grant_second_tenant_admin(
    db_url: str,
    *,
    tenant_id: UUID,
    employee_id: UUID,
) -> None:
    engine = create_platform_engine(db_url)
    factory = create_platform_session_factory(engine)
    pool = TenantEnginePool()
    try:
        async with (
            factory() as p_sess,
            open_tenant_session(tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
        ):
            root_dept_id = (
                await t_sess.execute(select(Department.id).where(Department.parent_id.is_(None)))
            ).scalar_one()
            ta_role = (
                await t_sess.execute(select(Role).where(Role.code == "tenant_admin", Role.is_builtin.is_(True)))
            ).scalar_one()
            t_sess.add(
                EmployeeRoleAssignment(
                    id=uuid4(),
                    employee_id=employee_id,
                    role_id=ta_role.id,
                    department_id=root_dept_id,
                    expires_at=None,
                )
            )
            await t_sess.commit()
    finally:
        await pool.dispose_all()
        await dispose_all_tenant_engines()
        await engine.dispose()


def test_s3b_approval_notifications_platform_tenant_dedupe_and_link_target(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """验证平台与租户审批创建/决定各产生 1 条站内通知、approvals.detail 跳转与去重幂等。"""
    storage_root = (tmp_path / "storage").resolve()
    storage_root.mkdir(parents=True, exist_ok=True)
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        sample = asyncio.run(build_golden_sample(db_url))
        tenant_a = sample.tenants["A"]
        wang_fang = sample.accounts["王芳"]
        zhao_lei = sample.accounts["赵磊"]
        try:
            admin_a_id, admin_a_user, _admin_b_id, admin_b_user, ban_target_id = asyncio.run(
                _seed_platform_accounts(db_url, password=GOLDEN_ACCOUNT_PASSWORD)
            )
            # 在租户 alpha 中将王芳授予租户管理员，形成双租户管理员（admin + wang_fang）
            asyncio.run(
                _grant_second_tenant_admin(
                    db_url,
                    tenant_id=tenant_a.tenant_id,
                    employee_id=wang_fang.employee_ids_by_tenant["A"],
                )
            )

            settings = _build_settings(db_url, storage_root)
            app = create_app(settings=settings)
            with TestClient(app) as client:
                # 1. 平台侧：admin_a 发起封禁平台账号审批 -> admin_b 收到 approval.pending (important)
                tok_plat_a = _login_platform(client, username=admin_a_user, password=GOLDEN_ACCOUNT_PASSWORD)
                tok_plat_b = _login_platform(client, username=admin_b_user, password=GOLDEN_ACCOUNT_PASSWORD)

                r_create_p = client.post(
                    "/api/v1/platform/approvals",
                    headers=_auth(tok_plat_a),
                    json={
                        "action": "ban_platform_account",
                        "target_id": str(ban_target_id),
                        "reason": "违规操作需封禁",
                    },
                )
                assert r_create_p.status_code == 201, r_create_p.text
                plat_approval = r_create_p.json()
                plat_approval_id = plat_approval["approval_id"]

                # 审批人 admin_b 收到 1 条 approval.pending（important），跳转到 approvals.detail
                r_b_list = client.get("/api/v1/me/notifications", headers=_auth(tok_plat_b))
                assert r_b_list.status_code == 200, r_b_list.text
                b_items = [
                    it for it in r_b_list.json()["items"] if it["template_code"] == TemplateCode.APPROVAL_PENDING.value
                ]
                assert len(b_items) == 1
                assert b_items[0]["level"] == "important"
                assert b_items[0]["link"] == {
                    "target": LinkTarget.APPROVALS_DETAIL.value,
                    "params": {"approval_id": plat_approval_id},
                }

                # 发起人 admin_a 不应收到自己发起的待审通知
                r_a_before = client.get("/api/v1/me/notifications", headers=_auth(tok_plat_a))
                assert r_a_before.status_code == 200
                assert not any(
                    it["template_code"] == TemplateCode.APPROVAL_PENDING.value for it in r_a_before.json()["items"]
                )

                # admin_b 拒绝该审批 -> admin_a 收到 1 条 approval.decided (normal)
                r_reject_p = client.post(
                    f"/api/v1/platform/approvals/{plat_approval_id}/reject",
                    headers=_auth(tok_plat_b),
                    json={"version": plat_approval["version"], "comment": "证据不足驳回"},
                )
                assert r_reject_p.status_code == 200, r_reject_p.text
                assert r_reject_p.json()["status"] == "rejected"

                # 重复拒绝返回版本/状态冲突，不产生重复通知
                r_reject_again = client.post(
                    f"/api/v1/platform/approvals/{plat_approval_id}/reject",
                    headers=_auth(tok_plat_b),
                    json={"version": r_reject_p.json()["version"], "comment": "重复拒绝"},
                )
                assert r_reject_again.status_code == 409
                assert r_reject_again.json()["code"] == ErrorCode.APPROVAL_STATE_CONFLICT.value

                # 直接验证同 dedupe_key 幂等去重不会插入第二行
                async def _retry_dedupe() -> int:
                    eng = create_platform_engine(db_url)
                    fac = create_platform_session_factory(eng)
                    try:
                        async with fac() as sess, sess.begin():
                            res = await notify_platform(
                                sess,
                                recipients=[AccountRecipient(account_id=admin_a_id)],
                                template=TemplateCode.APPROVAL_DECIDED,
                                variables={
                                    "action_label": "封禁平台账号",
                                    "target_summary": "重复投递测试",
                                    "outcome_label": "拒绝",
                                },
                                dedupe_key=f"approval:{plat_approval_id}:rejected",
                                link=NotificationLink(
                                    target=LinkTarget.APPROVALS_DETAIL,
                                    params={"approval_id": plat_approval_id},
                                ),
                            )
                            return res.deduplicated
                    finally:
                        await eng.dispose()

                assert asyncio.run(_retry_dedupe()) == 1

                r_a_after = client.get("/api/v1/me/notifications", headers=_auth(tok_plat_a))
                assert r_a_after.status_code == 200
                decided_items = [
                    it for it in r_a_after.json()["items"] if it["template_code"] == TemplateCode.APPROVAL_DECIDED.value
                ]
                assert len(decided_items) == 1
                assert decided_items[0]["level"] == "normal"
                assert "拒绝" in decided_items[0]["title"]
                assert decided_items[0]["link"] == {
                    "target": LinkTarget.APPROVALS_DETAIL.value,
                    "params": {"approval_id": plat_approval_id},
                }

                # 2. 租户侧：租户管理员 A（admin_a）发起授予租户管理员给赵磊 -> 租户管理员 B（王芳）收到 pending，
                # 批准后 A 收到 decided
                tok_t_a = _login_tenant(
                    client,
                    username=tenant_a.initial_admin_username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                tok_t_b = _login_tenant(
                    client,
                    username=wang_fang.username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )

                # 同时核验 /session/me 返回 display.announcement_max_min_read_seconds
                r_me = client.get("/api/v1/session/me", headers=_auth(tok_t_a))
                assert r_me.status_code == 200
                assert r_me.json()["display"]["announcement_max_min_read_seconds"] == 60

                r_create_t = client.post(
                    "/api/v1/tenant/approvals",
                    headers=_auth(tok_t_a),
                    json={
                        "action": "grant_tenant_admin",
                        "employee_id": str(zhao_lei.employee_ids_by_tenant["A"]),
                        "reason": "补充租户备份管理员",
                    },
                )
                assert r_create_t.status_code == 201, r_create_t.text
                t_approval = r_create_t.json()
                t_approval_id = t_approval["approval_id"]

                r_tb_notifs = client.get("/api/v1/me/notifications", headers=_auth(tok_t_b))
                assert r_tb_notifs.status_code == 200
                tb_pending = [
                    it
                    for it in r_tb_notifs.json()["items"]
                    if it["template_code"] == TemplateCode.APPROVAL_PENDING.value
                ]
                assert len(tb_pending) == 1
                assert tb_pending[0]["level"] == "important"
                assert tb_pending[0]["link"] == {
                    "target": LinkTarget.APPROVALS_DETAIL.value,
                    "params": {"approval_id": t_approval_id},
                }

                r_approve_t = client.post(
                    f"/api/v1/tenant/approvals/{t_approval_id}/approve",
                    headers=_auth(tok_t_b),
                    json={"version": t_approval["version"], "comment": "核实无误批准"},
                )
                assert r_approve_t.status_code == 200, r_approve_t.text
                assert r_approve_t.json()["status"] == "executed"

                r_ta_notifs = client.get("/api/v1/me/notifications", headers=_auth(tok_t_a))
                assert r_ta_notifs.status_code == 200
                ta_decided = [
                    it
                    for it in r_ta_notifs.json()["items"]
                    if it["template_code"] == TemplateCode.APPROVAL_DECIDED.value
                ]
                assert len(ta_decided) == 1
                assert ta_decided[0]["level"] == "normal"
                assert "批准并执行成功" in ta_decided[0]["title"]
                assert ta_decided[0]["link"] == {
                    "target": LinkTarget.APPROVALS_DETAIL.value,
                    "params": {"approval_id": t_approval_id},
                }
        finally:
            asyncio.run(cleanup_golden_sample(sample))
