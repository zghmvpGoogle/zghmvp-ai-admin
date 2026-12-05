"""个人中心后端接口、改邮箱、本人会话列表/下线与跨工作区改密撤销集成测试（#96 E1–E4）。"""

from __future__ import annotations

import asyncio
import json
import secrets
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select

import app.modules.tenants.service as tenants_service
from app.auth.permissions import PermissionScope, list_permission_codes
from app.core.errors import ErrorCode
from app.core.secret_box import generate_encryption_key
from app.core.security import hash_password
from app.core.settings import AppEnv, Settings
from app.core.tokens import CSRF_HEADER_NAME, CSRF_HEADER_VALUE
from app.db.platform.accounts import PlatformAccount, PlatformAdmin, PlatformAdminStatus
from app.db.platform.audit import AuditAction, PlatformAuditLog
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
from app.db.tenant.audit import TenantAuditEvent
from app.db.tenant.departments import Department
from app.db.tenant.employees import Employee, EmployeeType
from app.main import create_app
from app.modules.tenants.schemas import PROVISIONING_STEPS, TenantProvisionPayload
from app.tenancy import (
    TenantEnginePool,
    dispose_all_tenant_engines,
    drop_tenant_database,
    open_tenant_session,
    tenant_database_name,
)
from tests.conftest import TEST_STORAGE_ROOT, temporary_platform_database


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _make_settings(platform_db_url: str, *, signing_key: str) -> Settings:
    return Settings(
        app_env=AppEnv.DEVELOPMENT,
        platform_database_url=SecretStr(platform_db_url),
        token_signing_key=SecretStr(signing_key),
        config_encryption_key=SecretStr(generate_encryption_key()),
        file_storage_root=str(TEST_STORAGE_ROOT),
    )


async def _bootstrap_dual_tenants(
    platform_db_url: str,
    *,
    user_password: str,
    other_password: str,
) -> tuple[UUID, str, str, UUID, str, str, str, str, str]:
    """创建同时拥有平台管理身份与两个租户成员身份的账号 + 另一无关账号。"""
    suffix = secrets.token_hex(4)
    t1_code = f"p1_{suffix}"
    t2_code = f"p2_{suffix}"
    t1_db = tenant_database_name(t1_code)
    t2_db = tenant_database_name(t2_code)
    t1_id = uuid4()
    t2_id = uuid4()
    attempt1 = uuid4()
    attempt2 = uuid4()
    user_uname = f"profuser_{suffix}"
    other_uname = f"otheruser_{suffix}"
    phone_canary = "13812345678"

    engine = create_platform_engine(platform_db_url)
    sf = create_platform_session_factory(engine)
    pool = TenantEnginePool()
    try:
        async with sf() as s:
            user_acc = PlatformAccount(
                username=user_uname,
                email=f"{user_uname}@example.com",
                display_name="张个人",
                password_hash=hash_password(user_password),
                password_change_required=False,
            )
            other_acc = PlatformAccount(
                username=other_uname,
                email=f"{other_uname}@example.com",
                display_name="李他人",
                password_hash=hash_password(other_password),
                password_change_required=False,
            )
            plan = Plan(
                code=f"plan_{suffix}",
                name="个人中心测试套餐",
                status=PlanStatus.ENABLED,
                permission_codes=list(list_permission_codes(scope=PermissionScope.TENANT)),
            )
            s.add_all([user_acc, other_acc, plan])
            await s.flush()
            s.add(PlatformAdmin(account_id=user_acc.id, status=PlatformAdminStatus.ENABLED))

            for tid, tcode, tname, tdb, att in (
                (t1_id, t1_code, "租户甲", t1_db, attempt1),
                (t2_id, t2_code, "租户乙", t2_db, attempt2),
            ):
                s.add(
                    Tenant(
                        id=tid,
                        code=tcode,
                        name=tname,
                        plan_id=plan.id,
                        lifecycle_status=TenantLifecycleStatus.PROVISIONING,
                        database_name=tdb,
                        initial_admin_account_id=user_acc.id,
                        provisioning_attempt_id=att,
                        initiated_by_account_id=user_acc.id,
                    )
                )
                for step_num, step_key, _title in PROVISIONING_STEPS:
                    s.add(
                        TenantProvisioningStep(
                            tenant_id=tid,
                            step_number=step_num,
                            step_key=ProvisioningStepKey(step_key),
                            status=ProvisioningStepStatus.PENDING,
                        )
                    )
            user_id = user_acc.id
            other_id = other_acc.id
            await s.commit()

        for tid, att in ((t1_id, attempt1), (t2_id, attempt2)):
            assert await tenants_service.execute_tenant_provisioning(
                platform_session_factory=sf,
                payload=TenantProvisionPayload(
                    payload_version=1,
                    tenant_id=tid,
                    attempt_id=att,
                    initiated_by_account_id=user_id,
                ),
                engine_pool=pool,
            )

        # 给租户甲的该员工设置手机号与岗位，并把 other_acc 加入租户甲方便测跨账号隔离
        async with sf() as s:
            s.add(
                TenantMembership(
                    account_id=other_id,
                    tenant_id=t1_id,
                    status=TenantMembershipStatus.ACTIVE,
                )
            )
            await s.commit()

        async with (
            sf() as s,
            open_tenant_session(t1_id, platform_session=s, engine_pool=pool) as ts,
        ):
            emp = (await ts.execute(select(Employee).where(Employee.account_id == user_id))).scalar_one()
            emp.phone = phone_canary
            emp.position = "首席分析师"
            root_dept = (await ts.execute(select(Department).where(Department.parent_id.is_(None)))).scalar_one()
            ts.add(
                Employee(
                    id=uuid4(),
                    account_id=other_id,
                    employee_type=EmployeeType.MEMBER.value,
                    employee_no="OTHER-01",
                    display_name="李他人",
                    primary_department_id=root_dept.id,
                )
            )
            await ts.commit()

        return t1_id, t1_code, t1_db, t2_id, t2_code, t2_db, user_uname, other_uname, phone_canary
    finally:
        await pool.dispose_all()
        await dispose_all_tenant_engines()
        await engine.dispose()


def test_profile_e1_e2_e3_e4_and_audit_redaction(platform_admin_url: str) -> None:
    """验收 E1（租户改密撤其他全部工作区会话）、E2（本人会话列表与下线）、E3（资料与改邮箱）、E4（需改密拦截）。"""
    signing_key = secrets.token_urlsafe(32)
    initial_pw = "Profile#Pass1!"
    new_pw = "Profile#Pass2!"
    other_pw = "OtherUser#Pass1!"

    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        (
            t1_id,
            t1_code,
            t1_db,
            t2_id,
            t2_code,
            t2_db,
            user_uname,
            other_uname,
            phone_canary,
        ) = asyncio.run(
            _bootstrap_dual_tenants(
                p_url,
                user_password=initial_pw,
                other_password=other_pw,
            )
        )
        try:
            settings = _make_settings(p_url, signing_key=signing_key)
            app = create_app(settings=settings, env_file=None)
            with (
                TestClient(app) as client_t1,
                TestClient(app) as client_plat,
                TestClient(app) as client_t2,
                TestClient(app) as client_other,
            ):
                # 1) 三个独立浏览器客户端同时登录同一账号：租户甲、平台管理、租户乙
                r_l1 = client_t1.post(
                    "/api/v1/session/login",
                    json={"login": user_uname, "password": initial_pw},
                    headers={"User-Agent": "Browser-T1"},
                )
                assert r_l1.status_code == 200
                tok_t1 = str(
                    client_t1.post(
                        "/api/v1/session/tenant",
                        headers=_auth(str(r_l1.json()["access_token"])),
                        json={"tenant_id": str(t1_id)},
                    ).json()["access_token"]
                )

                r_lp = client_plat.post(
                    "/api/v1/session/login",
                    json={"login": user_uname, "password": initial_pw},
                    headers={"User-Agent": "Browser-Platform"},
                )
                assert r_lp.status_code == 200
                tok_plat = str(
                    client_plat.post(
                        "/api/v1/session/platform",
                        headers=_auth(str(r_lp.json()["access_token"])),
                    ).json()["access_token"]
                )

                r_l2 = client_t2.post(
                    "/api/v1/session/login",
                    json={"login": user_uname, "password": initial_pw},
                    headers={"User-Agent": "Browser-T2"},
                )
                assert r_l2.status_code == 200
                tok_t2 = str(
                    client_t2.post(
                        "/api/v1/session/tenant",
                        headers=_auth(str(r_l2.json()["access_token"])),
                        json={"tenant_id": str(t2_id)},
                    ).json()["access_token"]
                )

                # 另一无关账号登录（用于测跨账号下线返回 NOT_FOUND）
                r_lo = client_other.post(
                    "/api/v1/session/login",
                    json={"login": other_uname, "password": other_pw},
                )
                assert r_lo.status_code == 200
                tok_other = str(r_lo.json()["access_token"])
                other_sessions = client_other.get("/api/v1/profile/sessions", headers=_auth(tok_other)).json()["items"]
                other_session_id = other_sessions[0]["session_id"]

                # 2) E3: 租户工作会话 getMyProfile 返回本人手机号原文且无 sensitive_viewed 审计；平台会话 employee=null
                r_prof_t1 = client_t1.get("/api/v1/profile/me", headers=_auth(tok_t1))
                assert r_prof_t1.status_code == 200, r_prof_t1.text
                prof_t1 = r_prof_t1.json()
                assert prof_t1["account"]["username"] == user_uname
                assert prof_t1["account"]["is_platform_admin"] is True
                assert prof_t1["workspace"] == {
                    "session_type": "tenant",
                    "tenant": {"code": t1_code, "name": "租户甲"},
                }
                assert prof_t1["employee"] is not None
                assert prof_t1["employee"]["phone"] == phone_canary
                assert prof_t1["employee"]["position"] == "首席分析师"
                assert len(prof_t1["employee"]["role_assignments"]) >= 1

                r_prof_plat = client_plat.get("/api/v1/profile/me", headers=_auth(tok_plat))
                assert r_prof_plat.status_code == 200
                assert r_prof_plat.json()["workspace"] == {"session_type": "platform", "tenant": None}
                assert r_prof_plat.json()["employee"] is None

                async def _assert_no_sensitive_viewed_audit() -> None:
                    eng = create_platform_engine(p_url)
                    sf = create_platform_session_factory(eng)
                    try:
                        async with sf() as ps, open_tenant_session(t1_id, platform_session=ps) as ts:
                            events = list(
                                (
                                    await ts.execute(
                                        select(TenantAuditEvent).where(TenantAuditEvent.action == "sensitive_viewed")
                                    )
                                )
                                .scalars()
                                .all()
                            )
                            assert events == []
                    finally:
                        await dispose_all_tenant_engines()
                        await eng.dispose()

                asyncio.run(_assert_no_sensitive_viewed_audit())

                # 3) E2: 列出本人活跃会话（当前会话恒在第一行）、下线当前被拒、下线他人 404、下线指定、下线其他全部
                r_sess_list = client_t1.get("/api/v1/profile/sessions", headers=_auth(tok_t1))
                assert r_sess_list.status_code == 200
                sess_body = r_sess_list.json()
                assert sess_body["total"] == 3
                assert sess_body["items"][0]["is_current"] is True
                assert sess_body["items"][0]["tenant_name"] == "租户甲"
                current_sid = sess_body["items"][0]["session_id"]
                other_own_sids = [item["session_id"] for item in sess_body["items"][1:]]
                assert len(other_own_sids) == 2

                # 下线当前会话 -> 422 current_session
                r_self_cur = client_t1.post(
                    f"/api/v1/profile/sessions/{current_sid}/revoke",
                    headers=_auth(tok_t1),
                )
                assert r_self_cur.status_code == 422
                assert r_self_cur.json()["detail"]["fields"][0]["code"] == "current_session"

                # 下线他人会话 / 不存在会话 -> 404 NOT_FOUND
                assert (
                    client_t1.post(
                        f"/api/v1/profile/sessions/{other_session_id}/revoke",
                        headers=_auth(tok_t1),
                    ).status_code
                    == 404
                )
                assert (
                    client_t1.post(
                        f"/api/v1/profile/sessions/{uuid4()}/revoke",
                        headers=_auth(tok_t1),
                    ).status_code
                    == 404
                )

                # 找到租户乙对应的会话并单条下线
                t2_sid = next(i["session_id"] for i in sess_body["items"] if i["tenant_name"] == "租户乙")
                r_rev_one = client_t1.post(f"/api/v1/profile/sessions/{t2_sid}/revoke", headers=_auth(tok_t1))
                assert r_rev_one.status_code == 204
                # 再次下线已失效会话 -> 404
                assert (
                    client_t1.post(f"/api/v1/profile/sessions/{t2_sid}/revoke", headers=_auth(tok_t1)).status_code
                    == 404
                )
                # 租户乙下一次请求 AUTH_SESSION_REVOKED 且刷新被拒
                r_t2_after = client_t2.get("/api/v1/profile/me", headers=_auth(tok_t2))
                assert r_t2_after.status_code == 401
                assert r_t2_after.json()["code"] == ErrorCode.AUTH_SESSION_REVOKED.value
                r_t2_refresh = client_t2.post("/api/v1/session/refresh", headers={CSRF_HEADER_NAME: CSRF_HEADER_VALUE})
                assert r_t2_refresh.status_code == 401

                # 下线其他全部 -> 只留当前会话，返回 revoked_count == 1（平台会话）
                r_rev_others = client_t1.post("/api/v1/profile/sessions/revoke-others", headers=_auth(tok_t1))
                assert r_rev_others.status_code == 200
                assert r_rev_others.json() == {"revoked_count": 1}
                assert client_plat.get("/api/v1/profile/me", headers=_auth(tok_plat)).status_code == 401
                assert client_t1.get("/api/v1/profile/sessions", headers=_auth(tok_t1)).json()["total"] == 1

                # 4) E1: 重新建立平台会话 + 租户乙会话后，在租户甲会话中改密 -> 当前租户会话继续可用，另外两个会话被撤销
                r_lp2 = client_plat.post("/api/v1/session/login", json={"login": user_uname, "password": initial_pw})
                tok_plat2 = str(
                    client_plat.post(
                        "/api/v1/session/platform",
                        headers=_auth(str(r_lp2.json()["access_token"])),
                    ).json()["access_token"]
                )
                r_l2b = client_t2.post("/api/v1/session/login", json={"login": user_uname, "password": initial_pw})
                tok_t2b = str(
                    client_t2.post(
                        "/api/v1/session/tenant",
                        headers=_auth(str(r_l2b.json()["access_token"])),
                        json={"tenant_id": str(t2_id)},
                    ).json()["access_token"]
                )

                r_chpw = client_t1.post(
                    "/api/v1/session/password",
                    headers=_auth(tok_t1),
                    json={
                        "current_password": initial_pw,
                        "new_password": new_pw,
                        "new_password_confirm": new_pw,
                    },
                )
                assert r_chpw.status_code == 200, r_chpw.text
                chpw_body = r_chpw.json()
                assert chpw_body["session_type"] == "tenant"
                assert chpw_body["session_version"] == 3
                tok_t1_new = str(chpw_body["access_token"])
                # 当前租户会话用新令牌继续可用
                assert client_t1.get("/api/v1/profile/me", headers=_auth(tok_t1_new)).status_code == 200
                # 平台管理会话与租户乙会话下一次请求 AUTH_SESSION_REVOKED 且刷新被拒
                r_plat_rev = client_plat.get("/api/v1/session/me", headers=_auth(tok_plat2))
                assert r_plat_rev.status_code == 401
                assert r_plat_rev.json()["code"] == ErrorCode.AUTH_SESSION_REVOKED.value
                assert (
                    client_plat.post(
                        "/api/v1/session/refresh",
                        headers={CSRF_HEADER_NAME: CSRF_HEADER_VALUE},
                    ).status_code
                    == 401
                )
                r_t2_rev = client_t2.get("/api/v1/session/me", headers=_auth(tok_t2b))
                assert r_t2_rev.status_code == 401
                assert r_t2_rev.json()["code"] == ErrorCode.AUTH_SESSION_REVOKED.value
                assert (
                    client_t2.post(
                        "/api/v1/session/refresh",
                        headers={CSRF_HEADER_NAME: CSRF_HEADER_VALUE},
                    ).status_code
                    == 401
                )

                # 5) E3 改邮箱校验：缺密码 / 密码错 / 邮箱冲突 / 改成功并用新邮箱登录、旧邮箱不可登录
                old_email = f"{user_uname}@example.com"
                new_email = f"new_{user_uname}@example.com"

                # 仅改姓名无需当前密码
                r_name_only = client_t1.put(
                    "/api/v1/profile/me",
                    headers=_auth(tok_t1_new),
                    json={"display_name": "张新名", "email": old_email},
                )
                assert r_name_only.status_code == 200
                assert r_name_only.json()["account"]["display_name"] == "张新名"

                # 改邮箱缺当前密码 -> current_password_required
                r_no_pw = client_t1.put(
                    "/api/v1/profile/me",
                    headers=_auth(tok_t1_new),
                    json={"display_name": "张新名", "email": new_email},
                )
                assert r_no_pw.status_code == 422
                assert r_no_pw.json()["detail"]["fields"][0]["code"] == "current_password_required"

                # 改邮箱当前密码错误 -> invalid_current_password
                r_bad_pw = client_t1.put(
                    "/api/v1/profile/me",
                    headers=_auth(tok_t1_new),
                    json={"display_name": "张新名", "email": new_email, "current_password": "Wrong#Password9!"},
                )
                assert r_bad_pw.status_code == 422
                assert r_bad_pw.json()["detail"]["fields"][0]["code"] == "invalid_current_password"

                # 改邮箱为他人已占用邮箱 -> email_unavailable
                r_dup_email = client_t1.put(
                    "/api/v1/profile/me",
                    headers=_auth(tok_t1_new),
                    json={
                        "display_name": "张新名",
                        "email": f"{other_uname}@example.com",
                        "current_password": new_pw,
                    },
                )
                assert r_dup_email.status_code == 422
                assert r_dup_email.json()["detail"]["fields"][0]["code"] == "email_unavailable"

                # 改邮箱成功
                r_ok_email = client_t1.put(
                    "/api/v1/profile/me",
                    headers=_auth(tok_t1_new),
                    json={"display_name": "张新名", "email": new_email, "current_password": new_pw},
                )
                assert r_ok_email.status_code == 200
                assert r_ok_email.json()["account"]["email"] == new_email

                # 旧邮箱不可登录，新邮箱可登录
                assert (
                    client_t2.post("/api/v1/session/login", json={"login": old_email, "password": new_pw}).status_code
                    == 401
                )
                assert (
                    client_t2.post("/api/v1/session/login", json={"login": new_email, "password": new_pw}).status_code
                    == 200
                )

                # 6) E4: 需改密会话调用 5 个个人中心接口均返回 PASSWORD_CHANGE_REQUIRED
                async def _create_force_change_user() -> str:
                    eng = create_platform_engine(p_url)
                    sf = create_platform_session_factory(eng)
                    try:
                        async with sf() as s:
                            u = f"forcepw_{secrets.token_hex(3)}"
                            s.add(
                                PlatformAccount(
                                    username=u,
                                    email=f"{u}@example.com",
                                    display_name="待改密用户",
                                    password_hash=hash_password(other_pw),
                                    password_change_required=True,
                                )
                            )
                            await s.commit()
                            return u
                    finally:
                        await eng.dispose()

                force_uname = asyncio.run(_create_force_change_user())
                r_fl = client_other.post("/api/v1/session/login", json={"login": force_uname, "password": other_pw})
                assert r_fl.status_code == 200
                force_tok = str(r_fl.json()["access_token"])

                for method, path, body in (
                    ("GET", "/api/v1/profile/me", None),
                    ("PUT", "/api/v1/profile/me", {"display_name": "改名", "email": f"{force_uname}@example.com"}),
                    ("GET", "/api/v1/profile/sessions", None),
                    ("POST", f"/api/v1/profile/sessions/{uuid4()}/revoke", None),
                    ("POST", "/api/v1/profile/sessions/revoke-others", None),
                ):
                    resp = client_other.request(method, path, headers=_auth(force_tok), json=body)
                    assert resp.status_code == 403, f"{method} {path} -> {resp.status_code} {resp.text}"
                    assert resp.json()["code"] == ErrorCode.PASSWORD_CHANGE_REQUIRED.value

                # 7) 审计全文检索：平台审计明细不含密码、令牌、手机号原文、邮箱新值
                async def _verify_profile_audits() -> None:
                    eng = create_platform_engine(p_url)
                    sf = create_platform_session_factory(eng)
                    try:
                        async with sf() as s:
                            logs = list(
                                (
                                    await s.execute(
                                        select(PlatformAuditLog).where(
                                            PlatformAuditLog.action.in_(
                                                [
                                                    AuditAction.ACCOUNT_PROFILE_UPDATED,
                                                    AuditAction.SESSION_SELF_REVOKED,
                                                ]
                                            )
                                        )
                                    )
                                )
                                .scalars()
                                .all()
                            )
                            actions = {a.action for a in logs}
                            assert AuditAction.ACCOUNT_PROFILE_UPDATED in actions
                            assert AuditAction.SESSION_SELF_REVOKED in actions
                            for log in logs:
                                raw = json.dumps(log.detail, ensure_ascii=False)
                                assert initial_pw not in raw
                                assert new_pw not in raw
                                assert phone_canary not in raw
                                assert new_email not in raw
                                assert tok_t1 not in raw
                    finally:
                        await eng.dispose()

                asyncio.run(_verify_profile_audits())
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(drop_tenant_database(p_url, tenant_id=t1_id, tenant_code=t1_code, database_name=t1_db))
            asyncio.run(drop_tenant_database(p_url, tenant_id=t2_id, tenant_code=t2_code, database_name=t2_db))
