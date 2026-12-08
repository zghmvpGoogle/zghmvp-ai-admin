"""V2-Pack 3 季度权限复核与长期未登录成员自动停用全链路集成测试（覆盖 INV-1 至 INV-3）。"""

import asyncio
import secrets
from datetime import UTC, datetime, timedelta
from uuid import UUID

from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select, update

from app.auth.guard import get_clock
from app.auth.permissions import (
    AUTH_ACCESS_REVIEW_DECIDE,
    AUTH_ACCESS_REVIEW_MANAGE,
    AUTH_ACCESS_REVIEW_READ,
    ORG_DEPARTMENT_READ,
    USER_EMPLOYEE_READ,
)
from app.auth.tenant_audit import TenantAuditAction
from app.core.config_registry import SECURITY_INACTIVE_MEMBER_DISABLE_DAYS_KEY
from app.core.config_store import ConfigStore, bind_config_store
from app.core.errors import ErrorCode
from app.core.secret_box import SecretBox, generate_encryption_key
from app.core.settings import AppEnv, Settings
from app.db.platform.accounts import PlatformAccount, PlatformAccountStatus
from app.db.platform.audit import AuditAction, PlatformAuditLog
from app.db.platform.auth_sessions import ServerSession, SessionStatus, SessionType
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.platform.tenants import TenantMembership, TenantMembershipStatus
from app.db.tenant.access_reviews import AccessReviewCampaignStatus, AccessReviewDecision, AccessReviewGrantKind
from app.db.tenant.audit import TenantAuditEvent
from app.db.tenant.notifications import Notification
from app.main import create_app
from app.modules.access_reviews import service as access_reviews_service
from app.notifications.links import LinkTarget
from app.notifications.templates import TemplateCode
from app.tenancy import TenantEnginePool, open_tenant_session
from tests.conftest import TEST_STORAGE_ROOT, temporary_platform_database
from tests.fixtures.permission_matrix_sample import (
    GOLDEN_ACCOUNT_PASSWORD,
    build_golden_sample,
    cleanup_golden_sample,
)


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "X-Requested-With": "XMLHttpRequest"}


def _login_tenant(client: TestClient, *, username: str, tenant_id: UUID) -> str:
    client.cookies.clear()
    r1 = client.post("/api/v1/session/login", json={"login": username, "password": GOLDEN_ACCOUNT_PASSWORD})
    assert r1.status_code == 200, r1.text
    r2 = client.post(
        "/api/v1/session/tenant",
        headers=_auth(r1.json()["access_token"]),
        json={"tenant_id": str(tenant_id)},
    )
    assert r2.status_code == 200, r2.text
    client.cookies.clear()
    return str(r2.json()["access_token"])


def _make_settings(p_url: str, signing_key: str, enc_key: str) -> Settings:
    return Settings(
        platform_database_url=SecretStr(p_url),
        migration_database_url=SecretStr(p_url),
        token_signing_key=SecretStr(signing_key),
        config_encryption_key=SecretStr(enc_key),
        app_env=AppEnv.TEST,
        file_storage_root=TEST_STORAGE_ROOT,
    )


def test_access_reviews_campaign_scope_no_self_review_revoke_and_last_admin(platform_admin_url: str) -> None:
    """覆盖批次创建快照与通知、单管理员保底、部门域隔离、禁止自审 403、retain/revoke 失权与最后管理员保护。"""
    now_box = [datetime(2026, 12, 9, 10, 0, 0, tzinfo=UTC)]

    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        settings = _make_settings(p_url, secrets.token_hex(32), generate_encryption_key())
        app = create_app(settings=settings)
        app.dependency_overrides[get_clock] = lambda: lambda: now_box[0]
        tenant_a = sample.tenants["A"]
        sales1_a = str(tenant_a.departments["sales_1"])
        sales2_a = str(tenant_a.departments["sales_2"])

        try:
            with TestClient(app, base_url="https://testserver") as client:
                tok_admin = _login_tenant(
                    client, username=tenant_a.initial_admin_username, tenant_id=tenant_a.tenant_id
                )

                # 1) 在 sales_1 为员工 R2（张明）创建额外角色、用户组与直接授权，同时创建一个仅管辖 sales_1 的复核角色
                r_role_dept_reviewer = client.post(
                    "/api/v1/tenant/roles",
                    headers=_auth(tok_admin),
                    json={
                        "code": "sales1_reviewer",
                        "name": "销售一部复核员",
                        "data_scope": {"type": "department"},
                        "permission_codes": [
                            AUTH_ACCESS_REVIEW_READ,
                            AUTH_ACCESS_REVIEW_DECIDE,
                            USER_EMPLOYEE_READ,
                        ],
                    },
                )
                assert r_role_dept_reviewer.status_code == 201, r_role_dept_reviewer.text
                reviewer_role_id = r_role_dept_reviewer.json()["role_id"]

                r_role_extra = client.post(
                    "/api/v1/tenant/roles",
                    headers=_auth(tok_admin),
                    json={
                        "code": "sales1_org_reader",
                        "name": "销售一部部门只读",
                        "data_scope": {"type": "department"},
                        "permission_codes": [ORG_DEPARTMENT_READ],
                    },
                )
                assert r_role_extra.status_code == 201, r_role_extra.text
                extra_role_id = r_role_extra.json()["role_id"]

                # 给张明、李华、赵磊绑定测试角色
                emp_zhang = str(sample.accounts["张明"].employee_ids_by_tenant["A"])
                emp_li = str(sample.accounts["李华"].employee_ids_by_tenant["A"])
                emp_zhao = str(sample.accounts["赵磊"].employee_ids_by_tenant["A"])

                r_assign_zhang = client.post(
                    "/api/v1/tenant/roles/assignments",
                    headers=_auth(tok_admin),
                    json={"employee_id": emp_zhang, "role_id": reviewer_role_id, "department_id": sales1_a},
                )
                assert r_assign_zhang.status_code == 201, r_assign_zhang.text

                r_assign_li = client.post(
                    "/api/v1/tenant/roles/assignments",
                    headers=_auth(tok_admin),
                    json={"employee_id": emp_li, "role_id": extra_role_id, "department_id": sales1_a},
                )
                assert r_assign_li.status_code == 201, r_assign_li.text
                li_extra_assign_id = r_assign_li.json()["assignment_id"]

                # 创建一个用户组并加入李华
                r_grp = client.post(
                    "/api/v1/tenant/groups",
                    headers=_auth(tok_admin),
                    json={"code": "review_grp", "name": "复核测试组", "description": "用于权限复核回收测试"},
                )
                assert r_grp.status_code == 201, r_grp.text
                grp_id = r_grp.json()["group_id"]
                r_add_mem = client.post(
                    f"/api/v1/tenant/groups/{grp_id}/members",
                    headers=_auth(tok_admin),
                    json={"employee_ids": [emp_li]},
                )
                assert r_add_mem.status_code in (200, 201), r_add_mem.text

                # 给李华新增一条 sales_1 直接授权
                r_dg = client.post(
                    "/api/v1/tenant/grants/direct",
                    headers=_auth(tok_admin),
                    json={
                        "employee_id": emp_li,
                        "department_id": sales1_a,
                        "grant_type": "permission",
                        "permission_code": ORG_DEPARTMENT_READ,
                    },
                )
                assert r_dg.status_code == 201, r_dg.text
                li_dg_id = r_dg.json()["grant_id"]

                # 给赵磊（sales_2）分配一个 sales_2 角色，用于验证销售一部复核员看不到 sales_2 条目
                r_assign_zhao = client.post(
                    "/api/v1/tenant/roles/assignments",
                    headers=_auth(tok_admin),
                    json={"employee_id": emp_zhao, "role_id": extra_role_id, "department_id": sales2_a},
                )
                assert r_assign_zhao.status_code == 201, r_assign_zhao.text

                # 2) 验证服务账号禁止被授予 auth:access_review:* 权限
                r_sa_role = client.post(
                    "/api/v1/tenant/roles",
                    headers=_auth(tok_admin),
                    json={
                        "code": "sa_review_forbidden",
                        "name": "含权限复核权限的角色",
                        "data_scope": {"type": "department"},
                        "permission_codes": [AUTH_ACCESS_REVIEW_READ, AUTH_ACCESS_REVIEW_MANAGE],
                    },
                )
                assert r_sa_role.status_code == 201, r_sa_role.text
                r_sa_fail = client.post(
                    "/api/v1/tenant/service-accounts",
                    headers=_auth(tok_admin),
                    json={
                        "code": "sa_no_review",
                        "name": "禁止复核的服务账号",
                        "primary_department_id": sales1_a,
                        "role_assignments": [{"role_id": r_sa_role.json()["role_id"], "department_id": sales1_a}],
                    },
                )
                assert r_sa_fail.status_code == 403, r_sa_fail.text
                assert r_sa_fail.json()["code"] == ErrorCode.PERMISSION_DENIED

                # 3) 管理员手动发起权限复核批次（当前仅有 1 名 tenant_admin -> 其内置 tenant_admin 条目自动保底保留）
                r_create = client.post(
                    "/api/v1/tenant/access-reviews/campaigns",
                    headers=_auth(tok_admin),
                    json={"period_code": "2026-Q4", "title": "2026-Q4 季度权限复核测试"},
                )
                assert r_create.status_code == 201, r_create.text
                camp = r_create.json()
                camp_id = camp["campaign_id"]
                assert camp["period_code"] == "2026-Q4"
                assert camp["status"] == AccessReviewCampaignStatus.IN_PROGRESS.value
                assert camp["total_items"] >= 5
                assert camp["decided_items"] == 1  # 单租户管理员保底自动保留 1 条

                # 校验通知已通过 notify() 发送给具备复核权的负责人
                async def _check_notifications() -> list[Notification]:
                    engine = create_platform_engine(p_url)
                    factory = create_platform_session_factory(engine)
                    pool = TenantEnginePool()
                    try:
                        async with (
                            factory() as ps,
                            open_tenant_session(tenant_a.tenant_id, platform_session=ps, engine_pool=pool) as ts,
                        ):
                            return list(
                                (
                                    await ts.execute(
                                        select(Notification).where(
                                            Notification.template_code == TemplateCode.ACCESS_REVIEW_STARTED.value
                                        )
                                    )
                                )
                                .scalars()
                                .all()
                            )
                    finally:
                        await pool.dispose_all()
                        await engine.dispose()

                notifs = asyncio.run(_check_notifications())
                assert len(notifs) >= 2  # 至少租户管理员 + 张明
                assert all(n.link_target == LinkTarget.ACCESS_REVIEWS_DETAIL.value for n in notifs)
                assert all((n.link_params or {}).get("campaign_id") == camp_id for n in notifs)

                # 4) 验证单管理员保底自动保留条目内容
                r_all_items = client.get(
                    f"/api/v1/tenant/access-reviews/campaigns/{camp_id}/items",
                    headers=_auth(tok_admin),
                    params={"page_size": 100},
                )
                assert r_all_items.status_code == 200, r_all_items.text
                all_items = r_all_items.json()["items"]
                auto_retained = [it for it in all_items if it["decision"] == AccessReviewDecision.RETAIN.value]
                assert len(auto_retained) == 1
                assert auto_retained[0]["decision_note"] == "单租户管理员保底自动保留"

                # 5) 切换为销售一部复核员（张明）：
                tok_zhang = _login_tenant(
                    client, username=sample.accounts["张明"].username, tenant_id=tenant_a.tenant_id
                )
                r_zhang_items = client.get(
                    f"/api/v1/tenant/access-reviews/campaigns/{camp_id}/items",
                    headers=_auth(tok_zhang),
                    params={"page_size": 100},
                )
                assert r_zhang_items.status_code == 200, r_zhang_items.text
                zhang_items = r_zhang_items.json()["items"]
                # 仅可见 sales_1 部门域条目，不可见 sales_2（赵磊）条目
                assert all(it["department_id"] == sales1_a for it in zhang_items)

                # 尝试对 sales_2 条目提交复核 -> 越域返回 404
                zhao_item = next(it for it in all_items if it["department_id"] == sales2_a)
                r_cross_dept = client.post(
                    f"/api/v1/tenant/access-reviews/campaigns/{camp_id}/items/{zhao_item['item_id']}/decide",
                    headers=_auth(tok_zhang),
                    json={"decision": "retain", "note": "越域尝试"},
                )
                assert r_cross_dept.status_code == 404, r_cross_dept.text

                # 尝试自审本人条目 -> 403 PERMISSION_DENIED（不能复核本人的权限条目）
                zhang_self_item = next(
                    it
                    for it in zhang_items
                    if it["subject_employee_id"] == emp_zhang and it["decision"] == AccessReviewDecision.PENDING.value
                )
                assert zhang_self_item["can_decide"] is False
                r_self = client.post(
                    f"/api/v1/tenant/access-reviews/campaigns/{camp_id}/items/{zhang_self_item['item_id']}/decide",
                    headers=_auth(tok_zhang),
                    json={"decision": "retain"},
                )
                assert r_self.status_code == 403, r_self.text
                assert r_self.json()["code"] == ErrorCode.PERMISSION_DENIED
                assert "本人" in r_self.json()["message"]

                # 6) 张明对李华的 role_assignment、group_membership、direct_grant 全部选择收回 -> 立即生效失权
                tok_li = _login_tenant(client, username=sample.accounts["李华"].username, tenant_id=tenant_a.tenant_id)
                # 收回前：李华可访问部门树（拥有 org:department:read）
                assert client.get("/api/v1/tenant/org/departments", headers=_auth(tok_li)).status_code == 200

                li_role_item = next(
                    it
                    for it in zhang_items
                    if it["grant_kind"] == AccessReviewGrantKind.ROLE_ASSIGNMENT.value
                    and it["grant_ref_id"] == li_extra_assign_id
                )
                li_grp_item = next(
                    it
                    for it in zhang_items
                    if it["grant_kind"] == AccessReviewGrantKind.GROUP_MEMBERSHIP.value
                    and it["subject_employee_id"] == emp_li
                    and it["grant_ref_id"] == grp_id
                )
                li_dg_item = next(
                    it
                    for it in zhang_items
                    if it["grant_kind"] == AccessReviewGrantKind.DIRECT_GRANT.value and it["grant_ref_id"] == li_dg_id
                )

                for target_item in (li_role_item, li_grp_item, li_dg_item):
                    r_rev = client.post(
                        f"/api/v1/tenant/access-reviews/campaigns/{camp_id}/items/{target_item['item_id']}/decide",
                        headers=_auth(tok_zhang),
                        json={"decision": "revoke", "note": "岗位调整不再需要"},
                    )
                    assert r_rev.status_code == 200, r_rev.text
                    assert r_rev.json()["item"]["decision"] == AccessReviewDecision.REVOKE.value
                    assert r_rev.json()["item"]["revoke_applied"] is True

                # 收回后：李华立刻失去 org:department:read（策略版本已递增 + 缓存失效），返回 403
                r_li_after = client.get("/api/v1/tenant/org/departments", headers=_auth(tok_li))
                assert r_li_after.status_code == 403, r_li_after.text

                # 7) 管理员对其余全部待处理条目选择保留 -> 全部完成后批次自动流转为 completed
                r_rem = client.get(
                    f"/api/v1/tenant/access-reviews/campaigns/{camp_id}/items",
                    headers=_auth(tok_admin),
                    params={"decision": "pending", "page_size": 100},
                )
                assert r_rem.status_code == 200
                pending_items = r_rem.json()["items"]
                assert len(pending_items) >= 1
                last_resp = None
                for it in pending_items:
                    r_ret = client.post(
                        f"/api/v1/tenant/access-reviews/campaigns/{camp_id}/items/{it['item_id']}/decide",
                        headers=_auth(tok_admin),
                        json={"decision": "retain", "note": "确认保留"},
                    )
                    assert r_ret.status_code == 200, r_ret.text
                    last_resp = r_ret.json()
                assert last_resp is not None
                assert last_resp["campaign"]["status"] == AccessReviewCampaignStatus.COMPLETED.value
                assert last_resp["campaign"]["completed_at"] is not None
                assert last_resp["campaign"]["pending_items"] == 0

                # 8) 取消批次乐观锁测试：新发起一批，错误版本 409，正确版本成功取消
                r_camp2 = client.post(
                    "/api/v1/tenant/access-reviews/campaigns",
                    headers=_auth(tok_admin),
                    json={"period_code": "2026-Q4-M2", "title": "测试取消批次"},
                )
                assert r_camp2.status_code == 201
                camp2_id = r_camp2.json()["campaign_id"]
                r_bad_ver = client.post(
                    f"/api/v1/tenant/access-reviews/campaigns/{camp2_id}/cancel",
                    headers=_auth(tok_admin),
                    json={"expected_version": 99},
                )
                assert r_bad_ver.status_code == 409
                assert r_bad_ver.json()["code"] == ErrorCode.OBJECT_VERSION_CONFLICT

                r_cancel = client.post(
                    f"/api/v1/tenant/access-reviews/campaigns/{camp2_id}/cancel",
                    headers=_auth(tok_admin),
                    json={"expected_version": 1},
                )
                assert r_cancel.status_code == 200
                assert r_cancel.json()["status"] == AccessReviewCampaignStatus.CANCELLED.value

                # 9) 最后一名租户管理员防归零 409 守卫测试：
                #    新增第 2 名租户管理员（张明）-> 发起批次（2 名均为 pending）
                #    -> 收回第 1 名成功 -> 验证收回第 2 名被 409 LAST_TENANT_ADMIN 拦截。
                async def _grant_second_tenant_admin() -> UUID:
                    from app.auth.catalog_sync import TENANT_ADMIN_ROLE_CODE
                    from app.db.tenant.rbac import EmployeeRoleAssignment, Role

                    engine = create_platform_engine(p_url)
                    factory = create_platform_session_factory(engine)
                    pool = TenantEnginePool()
                    try:
                        async with (
                            factory() as ps,
                            open_tenant_session(tenant_a.tenant_id, platform_session=ps, engine_pool=pool) as ts,
                        ):
                            admin_role_id = (
                                await ts.execute(
                                    select(Role.id).where(
                                        Role.code == TENANT_ADMIN_ROLE_CODE, Role.is_builtin.is_(True)
                                    )
                                )
                            ).scalar_one()
                            assign = EmployeeRoleAssignment(
                                employee_id=UUID(emp_zhang),
                                role_id=admin_role_id,
                                department_id=tenant_a.departments["root"],
                            )
                            ts.add(assign)
                            await ts.commit()
                            return assign.id
                    finally:
                        await pool.dispose_all()
                        await engine.dispose()

                zhang_admin_assign_id = asyncio.run(_grant_second_tenant_admin())
                # 重新登录张明以拿到最新权限
                tok_zhang = _login_tenant(
                    client, username=sample.accounts["张明"].username, tenant_id=tenant_a.tenant_id
                )
                r_camp3 = client.post(
                    "/api/v1/tenant/access-reviews/campaigns",
                    headers=_auth(tok_admin),
                    json={"period_code": "2026-Q4-ADMIN", "title": "双管理员保底校验批次"},
                )
                assert r_camp3.status_code == 201
                camp3_id = r_camp3.json()["campaign_id"]
                assert r_camp3.json()["decided_items"] == 0  # 双管理员时不自动保留

                items3 = client.get(
                    f"/api/v1/tenant/access-reviews/campaigns/{camp3_id}/items",
                    headers=_auth(tok_admin),
                    params={"page_size": 100},
                ).json()["items"]
                zhang_admin_item = next(it for it in items3 if it["grant_ref_id"] == str(zhang_admin_assign_id))
                initial_admin_item = next(
                    it
                    for it in items3
                    if it["grant_kind"] == AccessReviewGrantKind.ROLE_ASSIGNMENT.value
                    and it["subject_employee_id"] != emp_zhang
                    and "tenant_admin" in it["grant_label"]
                )

                # 给赵磊分配一个有 root 域 auth:access_review:decide 的角色，作为第三方复核人
                r_role_global_rev = client.post(
                    "/api/v1/tenant/roles",
                    headers=_auth(tok_admin),
                    json={
                        "code": "global_reviewer",
                        "name": "全租户权限复核员",
                        "data_scope": {"type": "all"},
                        "permission_codes": [AUTH_ACCESS_REVIEW_READ, AUTH_ACCESS_REVIEW_DECIDE],
                    },
                )
                assert r_role_global_rev.status_code == 201
                r_assign_zhao_rev = client.post(
                    "/api/v1/tenant/roles/assignments",
                    headers=_auth(tok_admin),
                    json={
                        "employee_id": emp_zhao,
                        "role_id": r_role_global_rev.json()["role_id"],
                        "department_id": str(tenant_a.departments["root"]),
                    },
                )
                assert r_assign_zhao_rev.status_code == 201
                tok_zhao = _login_tenant(
                    client, username=sample.accounts["赵磊"].username, tenant_id=tenant_a.tenant_id
                )

                # 赵磊收回张明的 tenant_admin -> 成功（还剩初始管理员）
                r_rev_first = client.post(
                    f"/api/v1/tenant/access-reviews/campaigns/{camp3_id}/items/{zhang_admin_item['item_id']}/decide",
                    headers=_auth(tok_zhao),
                    json={"decision": "revoke", "note": "收回多余管理员"},
                )
                assert r_rev_first.status_code == 200, r_rev_first.text

                # 赵磊再尝试收回最后一名初始管理员的 tenant_admin -> 必须 409 LAST_TENANT_ADMIN！
                r_rev_last = client.post(
                    f"/api/v1/tenant/access-reviews/campaigns/{camp3_id}/items/{initial_admin_item['item_id']}/decide",
                    headers=_auth(tok_zhao),
                    json={"decision": "revoke", "note": "尝试收回最后管理员"},
                )
                assert r_rev_last.status_code == 409, r_rev_last.text
                assert r_rev_last.json()["code"] == ErrorCode.LAST_TENANT_ADMIN
        finally:
            asyncio.run(cleanup_golden_sample(sample))


def test_quarterly_sweep_idempotency_and_inactive_member_auto_disable(platform_admin_url: str) -> None:
    """覆盖：季度定时生成幂等、长期未登录成员自动停用（保底最后管理员、不影响其他租户/平台账号、撤销活跃会话、双审计）。"""
    base_now = datetime(2026, 12, 9, 10, 0, 0, tzinfo=UTC)

    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        settings = _make_settings(p_url, secrets.token_hex(32), generate_encryption_key())
        app = create_app(settings=settings)
        tenant_a = sample.tenants["A"]
        tenant_b = sample.tenants["B"]

        try:
            with TestClient(app, base_url="https://testserver") as client:
                tok_admin_a = _login_tenant(
                    client, username=tenant_a.initial_admin_username, tenant_id=tenant_a.tenant_id
                )
                # 将租户 A 的非活跃自动停用阈值收紧为 30 天
                r_get_cfg = client.get("/api/v1/tenant/settings", headers=_auth(tok_admin_a))
                assert r_get_cfg.status_code == 200, r_get_cfg.text
                cfg_ver = int(r_get_cfg.json()["config_version"])
                r_cfg = client.put(
                    "/api/v1/tenant/settings",
                    headers=_auth(tok_admin_a),
                    json={
                        "expected_version": cfg_ver,
                        "changes": [{"key": SECURITY_INACTIVE_MEMBER_DISABLE_DAYS_KEY, "action": "set", "value": 30}],
                    },
                )
                assert r_cfg.status_code == 200, r_cfg.text

                # 让李华先登录租户 A 建立一条活跃 tenant 会话
                _login_tenant(client, username=sample.accounts["李华"].username, tenant_id=tenant_a.tenant_id)

            async def _run_sweeps_and_verify() -> None:
                engine = create_platform_engine(p_url)
                factory = create_platform_session_factory(engine)
                pool = TenantEnginePool()
                try:
                    # 1) 季度定时巡检：首次为 A/B 均创建 2026-Q4，二次重复执行完全幂等跳过
                    q1 = await access_reviews_service.sweep_quarterly_access_reviews(
                        factory, engine_pool=pool, now=base_now
                    )
                    assert q1.period_code == "2026-Q4"
                    assert q1.created_count == 2
                    assert q1.failed_count == 0

                    q2 = await access_reviews_service.sweep_quarterly_access_reviews(
                        factory, engine_pool=pool, now=base_now
                    )
                    assert q2.created_count == 0
                    assert q2.skipped_count == 2

                    # 2) 构造长期未登录场景：
                    #    - 租户 A 初始管理员（唯一可用管理员）40 天未登录 -> 必须被保底跳过，绝不停用
                    #    - 租户 A 李华 40 天未登录且同时拥有租户 B 成员关系 ->
                    #      仅停用租户 A 成员关系并撤销其会话，保留平台账号与租户 B 成员关系 active。
                    stale_ts = base_now - timedelta(days=45)
                    async with factory() as ps, ps.begin():
                        li_acc_id = (
                            await ps.execute(
                                select(PlatformAccount.id).where(
                                    PlatformAccount.username == sample.accounts["李华"].username
                                )
                            )
                        ).scalar_one()
                        admin_a_acc_id = (
                            await ps.execute(
                                select(PlatformAccount.id).where(
                                    PlatformAccount.username == tenant_a.initial_admin_username
                                )
                            )
                        ).scalar_one()

                        # 给李华增加一条租户 B 的活跃成员关系（用于断言绝不影响其他租户）
                        ps.add(
                            TenantMembership(
                                tenant_id=tenant_b.tenant_id,
                                account_id=li_acc_id,
                                status=TenantMembershipStatus.ACTIVE,
                                created_at=base_now - timedelta(days=5),
                            )
                        )
                        await ps.execute(
                            update(PlatformAccount)
                            .where(PlatformAccount.id.in_([li_acc_id, admin_a_acc_id]))
                            .values(last_login_at=stale_ts)
                        )
                        await ps.execute(
                            update(TenantMembership)
                            .where(
                                TenantMembership.tenant_id == tenant_a.tenant_id,
                                TenantMembership.account_id.in_([li_acc_id, admin_a_acc_id]),
                            )
                            .values(created_at=stale_ts)
                        )

                    store = ConfigStore(
                        platform_engine=engine,
                        secret_box=SecretBox(settings.config_encryption_key.get_secret_value()),
                        engine_pool=pool,
                    )
                    await store.load_platform_snapshot()
                    with bind_config_store(store):
                        res_a = await access_reviews_service.run_inactive_member_disable_for_tenant(
                            factory, tenant_id=tenant_a.tenant_id, engine_pool=pool, now=base_now
                        )
                    assert res_a.threshold_days == 30
                    assert li_acc_id in res_a.disabled_account_ids
                    assert admin_a_acc_id not in res_a.disabled_account_ids
                    assert res_a.skipped_last_admin_count == 1
                    assert res_a.revoked_session_count >= 1

                    # 验证平台库状态与审计
                    async with factory() as ps:
                        li_acc = await ps.get(PlatformAccount, li_acc_id)
                        assert li_acc is not None
                        assert li_acc.status is PlatformAccountStatus.ACTIVE

                        mem_a = (
                            await ps.execute(
                                select(TenantMembership).where(
                                    TenantMembership.tenant_id == tenant_a.tenant_id,
                                    TenantMembership.account_id == li_acc_id,
                                )
                            )
                        ).scalar_one()
                        assert mem_a.status is TenantMembershipStatus.DISABLED

                        mem_b = (
                            await ps.execute(
                                select(TenantMembership).where(
                                    TenantMembership.tenant_id == tenant_b.tenant_id,
                                    TenantMembership.account_id == li_acc_id,
                                )
                            )
                        ).scalar_one()
                        assert mem_b.status is TenantMembershipStatus.ACTIVE

                        admin_mem_a = (
                            await ps.execute(
                                select(TenantMembership).where(
                                    TenantMembership.tenant_id == tenant_a.tenant_id,
                                    TenantMembership.account_id == admin_a_acc_id,
                                )
                            )
                        ).scalar_one()
                        assert admin_mem_a.status is TenantMembershipStatus.ACTIVE

                        active_li_sessions = (
                            (
                                await ps.execute(
                                    select(ServerSession).where(
                                        ServerSession.account_id == li_acc_id,
                                        ServerSession.current_tenant_id == tenant_a.tenant_id,
                                        ServerSession.session_type == SessionType.TENANT,
                                        ServerSession.status == SessionStatus.ACTIVE,
                                    )
                                )
                            )
                            .scalars()
                            .all()
                        )
                        assert len(active_li_sessions) == 0

                        p_audits = (
                            (
                                await ps.execute(
                                    select(PlatformAuditLog).where(
                                        PlatformAuditLog.action == AuditAction.MEMBERSHIP_INACTIVE_AUTO_DISABLED.value,
                                        PlatformAuditLog.target_id == str(li_acc_id),
                                    )
                                )
                            )
                            .scalars()
                            .all()
                        )
                        assert len(p_audits) == 1

                        async with open_tenant_session(tenant_a.tenant_id, platform_session=ps, engine_pool=pool) as ts:
                            t_audits = (
                                (
                                    await ts.execute(
                                        select(TenantAuditEvent).where(
                                            TenantAuditEvent.action
                                            == TenantAuditAction.EMPLOYEE_INACTIVE_AUTO_DISABLED.value
                                        )
                                    )
                                )
                                .scalars()
                                .all()
                            )
                            assert len(t_audits) == 1
                            assert t_audits[0].detail["account_id"] == str(li_acc_id)
                finally:
                    await pool.dispose_all()
                    await engine.dispose()

            asyncio.run(_run_sweeps_and_verify())
        finally:
            asyncio.run(cleanup_golden_sample(sample))
