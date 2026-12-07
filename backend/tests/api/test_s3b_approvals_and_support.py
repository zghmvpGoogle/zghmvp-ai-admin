"""S3B-P3 后端全链路测试：高危双人审批、独立性校验、CLI 第二审批、4 类执行器与排障授权（#107 / #110）。"""

import asyncio
import os
import secrets
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select, text

from app.auth.guard import get_clock
from app.auth.permissions import (
    APPROVAL_REQUEST_READ,
    ROLE_ROLE_READ,
    SUPPORT_ACCESS_READ,
    USER_EMPLOYEE_EDIT,
    USER_EMPLOYEE_READ,
)
from app.auth.policy_cache import GrantsCache
from app.auth.policy_version import PolicyChangePublisher
from app.auth.tenant_audit import TenantAuditAction
from app.core.errors import ErrorCode
from app.core.secret_box import generate_encryption_key
from app.core.security import hash_password
from app.core.settings import AppEnv, Settings
from app.db.platform.accounts import PlatformAccount, PlatformAccountStatus, PlatformAdmin, PlatformAdminStatus
from app.db.platform.approvals import HighRiskApproval
from app.db.platform.audit import AuditAction, PlatformAuditLog
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.platform.tenants import Tenant, TenantMembership, TenantMembershipStatus
from app.db.tenant.audit import TenantAuditEvent
from app.db.tenant.rbac import EmployeeRoleAssignment, Role
from app.main import create_app
from app.modules.roles import service as roles_service
from app.tasks.outbox_relay import relay_tenant_outbox
from app.tasks.worker import drain_queued_tasks_once, import_task_modules
from app.tenancy import TenantEnginePool, dispose_all_tenant_engines, open_tenant_session
from tests.conftest import TEST_STORAGE_ROOT, temporary_platform_database
from tests.fixtures.permission_matrix_sample import (
    GOLDEN_ACCOUNT_PASSWORD,
    build_golden_sample,
    cleanup_golden_sample,
)

BACKEND_ROOT = Path(__file__).resolve().parents[2]


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _make_settings(p_url: str, signing_key: str, enc_key: str, storage_root: Path | None = None) -> Settings:
    return Settings(
        platform_database_url=SecretStr(p_url),
        migration_database_url=SecretStr(p_url),
        token_signing_key=SecretStr(signing_key),
        config_encryption_key=SecretStr(enc_key),
        app_env=AppEnv.TEST,
        file_storage_root=storage_root or TEST_STORAGE_ROOT,
    )


def _login_platform(client: TestClient, *, username: str, password: str = GOLDEN_ACCOUNT_PASSWORD) -> str:
    client.cookies.clear()
    r1 = client.post("/api/v1/session/login", json={"login": username, "password": password})
    assert r1.status_code == 200, r1.text
    r2 = client.post("/api/v1/session/platform", headers=_auth(r1.json()["access_token"]))
    assert r2.status_code == 200, r2.text
    client.cookies.clear()
    return str(r2.json()["access_token"])


def _login_tenant(
    client: TestClient,
    *,
    username: str,
    tenant_id: UUID,
    password: str = GOLDEN_ACCOUNT_PASSWORD,
) -> str:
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


def _find_platform_admin(p_url: str) -> tuple[UUID, str]:
    async def _load() -> tuple[UUID, str]:
        eng = create_platform_engine(p_url)
        fac = create_platform_session_factory(eng)
        try:
            async with fac() as p_s:
                row = (
                    await p_s.execute(
                        select(PlatformAccount.id, PlatformAccount.username)
                        .join(PlatformAdmin, PlatformAdmin.account_id == PlatformAccount.id)
                        .order_by(PlatformAccount.created_at.asc())
                    )
                ).first()
                assert row is not None
                return row[0], str(row[1])
        finally:
            await eng.dispose()

    return asyncio.run(_load())


def _run_cli(
    args: list[str],
    *,
    p_url: str,
    signing_key: str,
    enc_key: str,
) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "PLATFORM_DATABASE_URL": p_url,
        "MIGRATION_DATABASE_URL": p_url,
        "TOKEN_SIGNING_KEY": signing_key,
        "CONFIG_ENCRYPTION_KEY": enc_key,
        "APP_ENV": "test",
        "FILE_STORAGE_ROOT": str(TEST_STORAGE_ROOT),
    }
    return subprocess.run(
        [sys.executable, "-m", "app.cli", *args],
        cwd=str(BACKEND_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )


def test_s3b_platform_approvals_modes_independence_cli_ban_and_delete_tenant(platform_admin_url: str) -> None:
    """覆盖 C1 平台模式锁定、C2 自审与 23h/25h 独立性、C3 CLI 第二审批与封禁解封全链路、C4 删除就绪租户。"""
    t0 = datetime.now(UTC)
    now_box = [t0]
    signing_key = secrets.token_hex(32)
    enc_key = generate_encryption_key()

    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        settings = _make_settings(p_url, signing_key, enc_key)
        app = create_app(settings=settings)
        app.dependency_overrides[get_clock] = lambda: lambda: now_box[0]

        tenant_b = sample.tenants["B"]
        victim_acc = sample.accounts["赵磊"]

        async def _prepare_accounts() -> tuple[UUID, UUID, str, str]:
            eng = create_platform_engine(p_url)
            fac = create_platform_session_factory(eng)
            try:
                async with fac() as p_s:
                    extra = PlatformAccount(
                        username="ban_target_extra",
                        display_name="待封禁普通用户",
                        email="ban_target_extra@example.com",
                        password_hash=hash_password(GOLDEN_ACCOUNT_PASSWORD),
                        password_change_required=False,
                    )
                    p_s.add(extra)
                    await p_s.flush()
                    adm = (
                        (
                            await p_s.execute(
                                select(PlatformAccount)
                                .join(PlatformAdmin, PlatformAdmin.account_id == PlatformAccount.id)
                                .order_by(PlatformAccount.created_at.asc())
                            )
                        )
                        .scalars()
                        .first()
                    )
                    assert adm is not None
                    await p_s.commit()
                    return adm.id, extra.id, adm.username, extra.username
            finally:
                await eng.dispose()

        plat_a_id, extra_id, plat_a_username, _extra_username = asyncio.run(_prepare_accounts())

        try:
            with (
                TestClient(app, base_url="https://testserver") as client,
                TestClient(app, base_url="https://testserver") as victim_client,
            ):
                tok_plat_a = _login_platform(client, username=plat_a_username)

                # 先让待封禁目标建立一条活跃会话（含 refresh cookie），验证封禁后登录/刷新/守卫拦截
                r_vic_login = victim_client.post(
                    "/api/v1/session/login",
                    json={"login": victim_acc.username, "password": GOLDEN_ACCOUNT_PASSWORD},
                )
                assert r_vic_login.status_code == 200
                vic_access = str(r_vic_login.json()["access_token"])

                # ── C1: 单平台管理员发起封禁单 -> 锁定为 platform_cli_single ──
                r_c1 = client.post(
                    "/api/v1/platform/approvals",
                    headers=_auth(tok_plat_a),
                    json={
                        "action": "ban_platform_account",
                        "target_id": str(victim_acc.account_id),
                        "reason": "账号存在异常操作，申请封禁",
                    },
                )
                assert r_c1.status_code == 201, r_c1.text
                cli_approval_id = r_c1.json()["approval_id"]
                assert r_c1.json()["mode"] == "platform_cli_single"
                assert r_c1.json()["status"] == "pending"
                assert r_c1.json()["can_approve"] is False
                assert r_c1.json()["cannot_approve_reason"] == "cli_required"

                # 同目标重复待审单 -> 409 APPROVAL_STATE_CONFLICT (duplicate_pending)
                r_dup = client.post(
                    "/api/v1/platform/approvals",
                    headers=_auth(tok_plat_a),
                    json={
                        "action": "ban_platform_account",
                        "target_id": str(victim_acc.account_id),
                        "reason": "重复申请",
                    },
                )
                assert r_dup.status_code == 409
                assert r_dup.json()["code"] == ErrorCode.APPROVAL_STATE_CONFLICT
                assert r_dup.json()["detail"]["reason"] == "duplicate_pending"

                # 网页端试图批准 platform_cli_single -> 409 APPROVAL_STATE_CONFLICT (cli_required)
                r_web_deny = client.post(
                    f"/api/v1/platform/approvals/{cli_approval_id}/approve",
                    headers=_auth(tok_plat_a),
                    json={"version": 1, "comment": "尝试网页批准"},
                )
                assert r_web_deny.status_code == 409
                assert r_web_deny.json()["code"] == ErrorCode.APPROVAL_STATE_CONFLICT
                assert r_web_deny.json()["detail"]["reason"] == "cli_required"

                # 尝试封禁最后一名可用平台管理员（先建第二名，稍后测 LAST_PLATFORM_ADMIN）
                # 补第二名可用平台管理员 plat_b（使用 CLI 或直接写入）-> 旧单模式保持 platform_cli_single 不变
                async def _add_second_platform_admin() -> tuple[UUID, str]:
                    eng = create_platform_engine(p_url)
                    fac = create_platform_session_factory(eng)
                    try:
                        async with fac() as p_s:
                            acc_b = PlatformAccount(
                                username="plat_admin_b",
                                display_name="第二平台管理员",
                                email="plat_admin_b@example.com",
                                password_hash=hash_password(GOLDEN_ACCOUNT_PASSWORD),
                                password_change_required=False,
                            )
                            p_s.add(acc_b)
                            await p_s.flush()
                            p_s.add(PlatformAdmin(account_id=acc_b.id, status=PlatformAdminStatus.ENABLED))
                            await p_s.commit()
                            return acc_b.id, acc_b.username
                    finally:
                        await eng.dispose()

                plat_b_id, plat_b_username = asyncio.run(_add_second_platform_admin())
                tok_plat_b = _login_platform(client, username=plat_b_username)

                # 旧单仍为 platform_cli_single，plat_b 网页审批同样报 cli_required
                r_old_detail = client.get(f"/api/v1/platform/approvals/{cli_approval_id}", headers=_auth(tok_plat_b))
                assert r_old_detail.status_code == 200
                assert r_old_detail.json()["mode"] == "platform_cli_single"

                # ── C3: 子进程运行 CLI approve-high-risk 对 platform_cli_single 封禁单执行成功 ──
                cli_ok = _run_cli(
                    [
                        "platform",
                        "approve-high-risk",
                        cli_approval_id,
                        "--operator",
                        "安全审计员王五",
                        "--reason",
                        "核验工单无误准予封禁",
                    ],
                    p_url=p_url,
                    signing_key=signing_key,
                    enc_key=enc_key,
                )
                assert cli_ok.returncode == 0, f"stdout={cli_ok.stdout} stderr={cli_ok.stderr}"
                assert cli_approval_id in cli_ok.stdout
                assert "ban_platform_account" in cli_ok.stdout
                assert "executed" in cli_ok.stdout
                # 绝不泄露密码/密钥/数据库连接串
                for secret_val in (GOLDEN_ACCOUNT_PASSWORD, signing_key, enc_key, p_url):
                    assert secret_val not in cli_ok.stdout
                    assert secret_val not in cli_ok.stderr

                # 重复对已执行单运行 CLI -> 非零退出且状态保持 executed
                cli_replay = _run_cli(
                    [
                        "platform",
                        "approve-high-risk",
                        cli_approval_id,
                        "--operator",
                        "安全审计员王五",
                        "--reason",
                        "重复执行",
                    ],
                    p_url=p_url,
                    signing_key=signing_key,
                    enc_key=enc_key,
                )
                assert cli_replay.returncode != 0
                assert "错误：" in cli_replay.stderr

                # 对不存在编号运行 CLI -> 非零退出
                cli_missing = _run_cli(
                    [
                        "platform",
                        "approve-high-risk",
                        str(uuid4()),
                        "--operator",
                        "安全审计员",
                        "--reason",
                        "测试不存在",
                    ],
                    p_url=p_url,
                    signing_key=signing_key,
                    enc_key=enc_key,
                )
                assert cli_missing.returncode != 0

                # 校验平台审计 high_risk_approval.approved_cli 明细完整
                async def _assert_cli_audit() -> None:
                    eng = create_platform_engine(p_url)
                    fac = create_platform_session_factory(eng)
                    try:
                        async with fac() as p_s:
                            cli_action = AuditAction.HIGH_RISK_APPROVAL_APPROVED_CLI.value
                            logs = list(
                                (
                                    await p_s.execute(
                                        select(PlatformAuditLog).where(
                                            PlatformAuditLog.action == cli_action,
                                            PlatformAuditLog.target_id == cli_approval_id,
                                        )
                                    )
                                )
                                .scalars()
                                .all()
                            )
                            assert len(logs) == 1
                            detail = logs[0].detail or {}
                            assert detail.get("initiator_account_id") == str(plat_a_id)
                            assert detail.get("operator") == "安全审计员王五"
                            assert detail.get("reason") == "核验工单无误准予封禁"
                            assert detail.get("os_user")
                            assert detail.get("hostname")
                    finally:
                        await eng.dispose()

                asyncio.run(_assert_cli_audit())

                # 封禁后拦截：活跃会话守卫 -> AUTH_SESSION_REVOKED，刷新 -> AUTH_SESSION_REVOKED
                r_vic_me = victim_client.get("/api/v1/session/me", headers=_auth(vic_access))
                assert r_vic_me.status_code == 401
                assert r_vic_me.json()["code"] == ErrorCode.AUTH_SESSION_REVOKED

                r_vic_ref = victim_client.post(
                    "/api/v1/session/refresh",
                    headers={"X-Requested-With": "XMLHttpRequest"},
                )
                assert r_vic_ref.status_code == 401
                assert r_vic_ref.json()["code"] == ErrorCode.AUTH_SESSION_REVOKED

                # 登录：错密码 -> AUTH_INVALID_CREDENTIALS（不泄露封禁状态）；对密码 -> 403 AUTH_ACCOUNT_BANNED
                victim_client.cookies.clear()
                r_wrong_pw = victim_client.post(
                    "/api/v1/session/login",
                    json={"login": victim_acc.username, "password": "WrongPassword#999!"},
                )
                assert r_wrong_pw.status_code == 401
                assert r_wrong_pw.json()["code"] == ErrorCode.AUTH_INVALID_CREDENTIALS

                r_right_pw = victim_client.post(
                    "/api/v1/session/login",
                    json={"login": victim_acc.username, "password": GOLDEN_ACCOUNT_PASSWORD},
                )
                assert r_right_pw.status_code == 403
                assert r_right_pw.json()["code"] == ErrorCode.AUTH_ACCOUNT_BANNED

                # listPlatformAccounts 显示 banned 状态；unbanPlatformAccount 解封后恢复登录
                r_accs = client.get(
                    "/api/v1/platform/accounts",
                    headers=_auth(tok_plat_a),
                    params={"keyword": victim_acc.username, "status": "banned"},
                )
                assert r_accs.status_code == 200
                assert r_accs.json()["total"] == 1
                assert r_accs.json()["items"][0]["status"] == "banned"

                r_unban = client.post(
                    f"/api/v1/platform/accounts/{victim_acc.account_id}/unban",
                    headers=_auth(tok_plat_a),
                    json={"reason": "误封核实后解除封禁"},
                )
                assert r_unban.status_code == 200, r_unban.text
                assert r_unban.json()["status"] == "active"

                r_relogin = victim_client.post(
                    "/api/v1/session/login",
                    json={"login": victim_acc.username, "password": GOLDEN_ACCOUNT_PASSWORD},
                )
                assert r_relogin.status_code == 200

                # ── C1/C2: 2 名平台管理员 -> platform_web_dual + 自审与 23h/25h 独立性 + 版本冲突/拒绝/撤回/过期 ──
                r_web = client.post(
                    "/api/v1/platform/approvals",
                    headers=_auth(tok_plat_a),
                    json={
                        "action": "ban_platform_account",
                        "target_id": str(extra_id),
                        "reason": "双人审批测试申请",
                    },
                )
                assert r_web.status_code == 201, r_web.text
                web_approval_id = r_web.json()["approval_id"]
                assert r_web.json()["mode"] == "platform_web_dual"

                # CLI 对 Web 模式审批单 -> 非零退出且审批单不变
                cli_web_reject = _run_cli(
                    [
                        "platform",
                        "approve-high-risk",
                        web_approval_id,
                        "--operator",
                        "运维人员",
                        "--reason",
                        "越权走命令行",
                    ],
                    p_url=p_url,
                    signing_key=signing_key,
                    enc_key=enc_key,
                )
                assert cli_web_reject.returncode != 0

                # 自审 -> 403 APPROVAL_SELF_REVIEW (same_account)
                r_self = client.post(
                    f"/api/v1/platform/approvals/{web_approval_id}/approve",
                    headers=_auth(tok_plat_a),
                    json={"version": 1, "comment": "尝试自审"},
                )
                assert r_self.status_code == 403
                assert r_self.json()["code"] == ErrorCode.APPROVAL_SELF_REVIEW
                assert r_self.json()["detail"]["reason"] == "same_account"

                # 版本冲突 -> 409 OBJECT_VERSION_CONFLICT
                r_ver = client.post(
                    f"/api/v1/platform/approvals/{web_approval_id}/approve",
                    headers=_auth(tok_plat_b),
                    json={"version": 99, "comment": "旧版本"},
                )
                assert r_ver.status_code == 409
                assert r_ver.json()["code"] == ErrorCode.OBJECT_VERSION_CONFLICT

                # 撤回 -> cancelled
                r_cancel = client.post(
                    f"/api/v1/platform/approvals/{web_approval_id}/cancel",
                    headers=_auth(tok_plat_a),
                    json={"version": 1},
                )
                assert r_cancel.status_code == 200
                assert r_cancel.json()["status"] == "cancelled"

                # C2 独立性：plat_a 对 plat_b 停用后再启用（写入 platform_admin.status_changed=enabled）
                r_dis_b = client.put(
                    f"/api/v1/platform/admins/{plat_b_id}/status",
                    headers=_auth(tok_plat_a),
                    json={"status": "disabled"},
                )
                assert r_dis_b.status_code == 200
                r_en_b = client.put(
                    f"/api/v1/platform/admins/{plat_b_id}/status",
                    headers=_auth(tok_plat_a),
                    json={"status": "enabled"},
                )
                assert r_en_b.status_code == 200
                tok_plat_b = _login_platform(client, username=plat_b_username)

                # 23 小时后：plat_a 发起新单 -> plat_b 审批被拒（enabled_by_initiator）
                now_box[0] = t0 + timedelta(hours=23)
                tok_plat_a = _login_platform(client, username=plat_a_username)
                tok_plat_b = _login_platform(client, username=plat_b_username)
                r_23h = client.post(
                    "/api/v1/platform/approvals",
                    headers=_auth(tok_plat_a),
                    json={
                        "action": "ban_platform_account",
                        "target_id": str(extra_id),
                        "reason": "23h 独立性窗口内测试",
                    },
                )
                assert r_23h.status_code == 201, r_23h.text
                app_23h_id = r_23h.json()["approval_id"]
                r_23h_approve = client.post(
                    f"/api/v1/platform/approvals/{app_23h_id}/approve",
                    headers=_auth(tok_plat_b),
                    json={"version": 1, "comment": "23h 复核"},
                )
                assert r_23h_approve.status_code == 403
                assert r_23h_approve.json()["code"] == ErrorCode.APPROVAL_SELF_REVIEW
                assert r_23h_approve.json()["detail"]["reason"] == "enabled_by_initiator"

                # 推过 24h TTL（到 48h）验证惰性过期 -> list 显示 expired，approve 落 expired
                now_box[0] = t0 + timedelta(hours=48)
                tok_plat_a = _login_platform(client, username=plat_a_username)
                tok_plat_b = _login_platform(client, username=plat_b_username)
                r_exp_det = client.get(f"/api/v1/platform/approvals/{app_23h_id}", headers=_auth(tok_plat_b))
                assert r_exp_det.status_code == 200
                assert r_exp_det.json()["status"] == "expired"
                r_exp_app = client.post(
                    f"/api/v1/platform/approvals/{app_23h_id}/approve",
                    headers=_auth(tok_plat_b),
                    json={"version": 1},
                )
                assert r_exp_app.status_code == 409
                assert r_exp_app.json()["code"] == ErrorCode.APPROVAL_STATE_CONFLICT
                assert r_exp_app.json()["detail"]["reason"] == "expired"

                # 25 小时以后（此刻 t0+48h > t0+25h）：plat_a 发起新单 -> plat_b 可以拒绝或批准
                r_25h = client.post(
                    "/api/v1/platform/approvals",
                    headers=_auth(tok_plat_a),
                    json={
                        "action": "ban_platform_account",
                        "target_id": str(extra_id),
                        "reason": "超过 24h 独立性窗口后发起",
                    },
                )
                assert r_25h.status_code == 201
                app_25h_id = r_25h.json()["approval_id"]
                r_25h_reject = client.post(
                    f"/api/v1/platform/approvals/{app_25h_id}/reject",
                    headers=_auth(tok_plat_b),
                    json={"version": 1, "comment": "核实无需封禁"},
                )
                assert r_25h_reject.status_code == 200
                assert r_25h_reject.json()["status"] == "rejected"

                # ── C4: 删除已就绪租户（未停用拒绝、执行前恢复启用落 failed、停用后执行删库并保留账号与审批历史）──
                # 就绪中租户发起删除 -> TENANT_STATE_CONFLICT
                r_del_active = client.post(
                    "/api/v1/platform/approvals",
                    headers=_auth(tok_plat_a),
                    json={
                        "action": "delete_tenant",
                        "target_id": str(tenant_b.tenant_id),
                        "reason": "未停用尝试删除",
                    },
                )
                assert r_del_active.status_code == 409
                assert r_del_active.json()["code"] == ErrorCode.TENANT_STATE_CONFLICT

                # 先停用租户 B -> 发起删除申请 -> 复核前重新启用 -> 批准落 failed（中文失败原因，库完好）
                r_dis_tb = client.post(
                    f"/api/v1/platform/tenants/{tenant_b.tenant_id}/disable",
                    headers=_auth(tok_plat_a),
                )
                assert r_dis_tb.status_code == 200
                r_del_req1 = client.post(
                    "/api/v1/platform/approvals",
                    headers=_auth(tok_plat_a),
                    json={
                        "action": "delete_tenant",
                        "target_id": str(tenant_b.tenant_id),
                        "reason": "测试执行前重启用失败",
                    },
                )
                assert r_del_req1.status_code == 201
                del_fail_id = r_del_req1.json()["approval_id"]

                r_en_tb = client.post(
                    f"/api/v1/platform/tenants/{tenant_b.tenant_id}/enable",
                    headers=_auth(tok_plat_a),
                )
                assert r_en_tb.status_code == 200

                r_del_fail_exec = client.post(
                    f"/api/v1/platform/approvals/{del_fail_id}/approve",
                    headers=_auth(tok_plat_b),
                    json={"version": 1, "comment": "尝试删除已重新启用的租户"},
                )
                assert r_del_fail_exec.status_code == 200, r_del_fail_exec.text
                assert r_del_fail_exec.json()["status"] == "failed"
                assert "停用" in (r_del_fail_exec.json()["failure_reason"] or "")

                # 再次停用租户 B -> 发起删除申请 -> plat_b 批准 -> executed 且物理删库、清理登记、保留账号与审批历史
                r_dis_tb2 = client.post(
                    f"/api/v1/platform/tenants/{tenant_b.tenant_id}/disable",
                    headers=_auth(tok_plat_a),
                )
                assert r_dis_tb2.status_code == 200
                r_del_req2 = client.post(
                    "/api/v1/platform/approvals",
                    headers=_auth(tok_plat_a),
                    json={
                        "action": "delete_tenant",
                        "target_id": str(tenant_b.tenant_id),
                        "reason": "租户已下线，申请彻底删除",
                    },
                )
                assert r_del_req2.status_code == 201
                del_ok_id = r_del_req2.json()["approval_id"]

                r_del_exec = client.post(
                    f"/api/v1/platform/approvals/{del_ok_id}/approve",
                    headers=_auth(tok_plat_b),
                    json={"version": 1, "comment": "核实停用并准予删库"},
                )
                assert r_del_exec.status_code == 200, r_del_exec.text
                assert r_del_exec.json()["status"] == "executed"

                # 核验数据库已物理删除、tenants & memberships 清空、platform_accounts 与 high_risk_approvals 保留
                async def _assert_tenant_deleted() -> None:
                    eng = create_platform_engine(p_url)
                    fac = create_platform_session_factory(eng)
                    try:
                        async with fac() as p_s:
                            db_exists = (
                                await p_s.execute(
                                    text("SELECT 1 FROM pg_database WHERE datname = :dn"),
                                    {"dn": tenant_b.database_name},
                                )
                            ).scalar_one_or_none()
                            assert db_exists is None
                            assert await p_s.get(Tenant, tenant_b.tenant_id) is None
                            mems = (
                                (
                                    await p_s.execute(
                                        select(TenantMembership).where(TenantMembership.tenant_id == tenant_b.tenant_id)
                                    )
                                )
                                .scalars()
                                .all()
                            )
                            assert mems == []
                            # 账号与审批历史仍保留
                            assert await p_s.get(PlatformAccount, extra_id) is not None
                            assert await p_s.get(HighRiskApproval, UUID(del_ok_id)) is not None
                            del_audits = (
                                (
                                    await p_s.execute(
                                        select(PlatformAuditLog).where(
                                            PlatformAuditLog.action == AuditAction.TENANT_DELETED.value,
                                            PlatformAuditLog.target_id == str(tenant_b.tenant_id),
                                        )
                                    )
                                )
                                .scalars()
                                .all()
                            )
                            assert len(del_audits) == 1
                    finally:
                        await eng.dispose()

                asyncio.run(_assert_tenant_deleted())

                # 最后一名可用平台管理员封禁拒绝（先禁用 plat_b，再尝试让 plat_a 封禁 plat_a 或先建新单测试）
                r_dis_b2 = client.put(
                    f"/api/v1/platform/admins/{plat_b_id}/status",
                    headers=_auth(tok_plat_a),
                    json={"status": "disabled"},
                )
                assert r_dis_b2.status_code == 200
                # 禁用 plat_b 后只剩 plat_a；自封禁被拒（cannot_ban_self）
                r_self_ban = client.post(
                    "/api/v1/platform/approvals",
                    headers=_auth(tok_plat_a),
                    json={
                        "action": "ban_platform_account",
                        "target_id": str(plat_a_id),
                        "reason": "不能封禁自己",
                    },
                )
                assert r_self_ban.status_code == 422
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_s3b_tenant_approvals_cross_platform_and_archive_export_single_download(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """覆盖 C5 租户审批与 #41、跨层级补位与幂等、以及 C6 全量归档导出一次性原子下载。"""
    t0 = datetime.now(UTC)
    now_box = [t0]
    storage_dir = tmp_path / "storage"
    storage_dir.mkdir(parents=True, exist_ok=True)

    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        settings = _make_settings(p_url, secrets.token_hex(32), generate_encryption_key(), storage_root=storage_dir)
        app = create_app(settings=settings)
        app.dependency_overrides[get_clock] = lambda: lambda: now_box[0]

        tenant_a = sample.tenants["A"]
        tenant_b = sample.tenants["B"]
        zm_acc = sample.accounts["张明"]
        lh_acc = sample.accounts["李华"]
        zm_emp_a = zm_acc.employee_ids_by_tenant["A"]
        lh_emp_a = lh_acc.employee_ids_by_tenant["A"]
        plat_admin_id_val, plat_admin_username = _find_platform_admin(p_url)

        try:
            with TestClient(app, base_url="https://testserver") as client:
                tok_ta_adm1 = _login_tenant(
                    client, username=tenant_a.initial_admin_username, tenant_id=tenant_a.tenant_id
                )
                tok_tb_adm = _login_tenant(
                    client, username=tenant_b.initial_admin_username, tenant_id=tenant_b.tenant_id
                )
                tok_plat = _login_platform(client, username=plat_admin_username)

                # ── #41 闭环：仅 1 名租户管理员发起全量导出 -> 409 APPROVAL_NO_SECOND_APPROVER ──
                r_41 = client.post(
                    "/api/v1/tenant/approvals",
                    headers=_auth(tok_ta_adm1),
                    json={
                        "action": "tenant_full_export",
                        "data_source": "users.employees",
                        "reason": "单管理员发起全量导出应被拒",
                    },
                )
                assert r_41.status_code == 409, r_41.text
                assert r_41.json()["code"] == ErrorCode.APPROVAL_NO_SECOND_APPROVER

                # ── C5: 单租户管理员发起 grant_tenant_admin -> 锁定为 tenant_cross_platform ──
                r_cross = client.post(
                    "/api/v1/tenant/approvals",
                    headers=_auth(tok_ta_adm1),
                    json={
                        "action": "grant_tenant_admin",
                        "employee_id": str(zm_emp_a),
                        "reason": "增补第二名租户管理员张明",
                    },
                )
                assert r_cross.status_code == 201, r_cross.text
                cross_id = r_cross.json()["approval_id"]
                assert r_cross.json()["mode"] == "tenant_cross_platform"

                # 租户侧试图审批跨层级单 -> 409 APPROVAL_STATE_CONFLICT (platform_review_required)
                r_cross_t_deny = client.post(
                    f"/api/v1/tenant/approvals/{cross_id}/approve",
                    headers=_auth(tok_ta_adm1),
                    json={"version": 1},
                )
                assert r_cross_t_deny.status_code == 409
                assert r_cross_t_deny.json()["code"] == ErrorCode.APPROVAL_STATE_CONFLICT
                assert r_cross_t_deny.json()["detail"]["reason"] == "platform_review_required"

                # 租户 B 访问租户 A 审批单 -> 404 NOT_FOUND
                r_cross_iso = client.get(f"/api/v1/tenant/approvals/{cross_id}", headers=_auth(tok_tb_adm))
                assert r_cross_iso.status_code == 404
                assert r_cross_iso.json()["code"] == ErrorCode.NOT_FOUND

                # 平台列表可见 tenant_cross_platform 单，且由平台管理员批准执行
                r_plat_list = client.get(
                    "/api/v1/platform/approvals",
                    headers=_auth(tok_plat),
                    params={"scope": "tenant"},
                )
                assert r_plat_list.status_code == 200
                assert any(item["approval_id"] == cross_id for item in r_plat_list.json()["items"])

                r_cross_ok = client.post(
                    f"/api/v1/platform/approvals/{cross_id}/approve",
                    headers=_auth(tok_plat),
                    json={"version": 1, "comment": "平台跨层级复核通过"},
                )
                assert r_cross_ok.status_code == 200, r_cross_ok.text
                assert r_cross_ok.json()["status"] == "executed"

                # 核验租户库中出现带 approval_id 的 tenant_admin 长期分配 + 幂等重放不新增第二条 + 双审计
                async def _verify_cross_grant_and_idempotency() -> None:
                    eng = create_platform_engine(p_url)
                    fac = create_platform_session_factory(eng)
                    pool = TenantEnginePool()
                    try:
                        async with (
                            fac() as p_s,
                            open_tenant_session(tenant_a.tenant_id, platform_session=p_s, engine_pool=pool) as t_s,
                        ):
                            assigns = list(
                                (
                                    await t_s.execute(
                                        select(EmployeeRoleAssignment)
                                        .join(Role, Role.id == EmployeeRoleAssignment.role_id)
                                        .where(
                                            EmployeeRoleAssignment.employee_id == zm_emp_a,
                                            Role.code == "tenant_admin",
                                        )
                                    )
                                )
                                .scalars()
                                .all()
                            )
                            assert len(assigns) == 1
                            assert assigns[0].approval_id == UUID(cross_id)
                            assert assigns[0].expires_at is None

                            # 幂等重放（模拟平台库提交失败后重放）-> 不新增第二条分配
                            replay = await roles_service.grant_tenant_admin_execute(
                                t_s,
                                tenant_id=tenant_a.tenant_id,
                                employee_id=zm_emp_a,
                                approval_id=UUID(cross_id),
                                actor_account_id=plat_admin_id_val,
                                actor_employee_id=None,
                                cross_tier=True,
                                publisher=PolicyChangePublisher(platform_engine=eng, cache=GrantsCache()),
                                now=t0,
                            )
                            assert replay["idempotent"] is True
                            await t_s.commit()

                            assigns_after = list(
                                (
                                    await t_s.execute(
                                        select(EmployeeRoleAssignment)
                                        .join(Role, Role.id == EmployeeRoleAssignment.role_id)
                                        .where(
                                            EmployeeRoleAssignment.employee_id == zm_emp_a,
                                            Role.code == "tenant_admin",
                                        )
                                    )
                                )
                                .scalars()
                                .all()
                            )
                            assert len(assigns_after) == 1
                    finally:
                        await pool.dispose_all()
                        await eng.dispose()

                asyncio.run(_verify_cross_grant_and_idempotency())

                # 现在租户 A 有 2 名可用租户管理员：ta_adm1 与 张明
                tok_zm = _login_tenant(client, username=zm_acc.username, tenant_id=tenant_a.tenant_id)

                # 发起 grant_tenant_admin（李华）-> tenant_dual，且不出现在平台列表
                r_dual = client.post(
                    "/api/v1/tenant/approvals",
                    headers=_auth(tok_ta_adm1),
                    json={
                        "action": "grant_tenant_admin",
                        "employee_id": str(lh_emp_a),
                        "reason": "租户双人审批增补李华",
                    },
                )
                assert r_dual.status_code == 201, r_dual.text
                dual_id = r_dual.json()["approval_id"]
                assert r_dual.json()["mode"] == "tenant_dual"

                r_plat_list2 = client.get("/api/v1/platform/approvals", headers=_auth(tok_plat))
                assert r_plat_list2.status_code == 200
                assert all(item["approval_id"] != dual_id for item in r_plat_list2.json()["items"])

                # 自审拒，张明批准通过
                r_dual_self = client.post(
                    f"/api/v1/tenant/approvals/{dual_id}/approve",
                    headers=_auth(tok_ta_adm1),
                    json={"version": 1},
                )
                assert r_dual_self.status_code == 403
                assert r_dual_self.json()["code"] == ErrorCode.APPROVAL_SELF_REVIEW

                r_dual_ok = client.post(
                    f"/api/v1/tenant/approvals/{dual_id}/approve",
                    headers=_auth(tok_zm),
                    json={"version": 1, "comment": "同意授予"},
                )
                assert r_dual_ok.status_code == 200, r_dual_ok.text
                assert r_dual_ok.json()["status"] == "executed"

                # ── C6: 全量归档导出（审批执行 -> 发件箱 + Worker 落盘 -> 仅发起人一次性下载）──
                r_exp_req = client.post(
                    "/api/v1/tenant/approvals",
                    headers=_auth(tok_ta_adm1),
                    json={
                        "action": "tenant_full_export",
                        "data_source": "users.employees",
                        "reason": "年度合规归档全量导出",
                    },
                )
                assert r_exp_req.status_code == 201, r_exp_req.text
                exp_app_id = r_exp_req.json()["approval_id"]
                assert r_exp_req.json()["mode"] == "tenant_dual"

                r_exp_ok = client.post(
                    f"/api/v1/tenant/approvals/{exp_app_id}/approve",
                    headers=_auth(tok_zm),
                    json={"version": 1, "comment": "合规归档批准"},
                )
                assert r_exp_ok.status_code == 200, r_exp_ok.text
                assert r_exp_ok.json()["status"] == "executed"
                export_id = r_exp_ok.json()["execution_result"]["export_id"]
                assert export_id

                async def _drain_export_worker() -> None:
                    eng = create_platform_engine(p_url)
                    fac = create_platform_session_factory(eng)
                    pool = TenantEnginePool()
                    try:
                        import_task_modules()
                        relay = await relay_tenant_outbox(tenant_a.tenant_id, fac, engine_pool=pool)
                        assert relay.relayed_count >= 1
                        await drain_queued_tasks_once(p_url, file_storage_root=storage_dir)
                    finally:
                        await pool.dispose_all()
                        await eng.dispose()

                asyncio.run(_drain_export_worker())

                # 非发起人（张明）尝试下载 -> 404 NOT_FOUND
                r_dl_other = client.get(
                    f"/api/v1/tenant/users/exports/{export_id}/file",
                    headers=_auth(tok_zm),
                )
                assert r_dl_other.status_code == 404
                assert r_dl_other.json()["code"] == ErrorCode.NOT_FOUND

                # 发起人第一次下载 -> 200（真实 xlsx 字节）
                r_dl_1 = client.get(
                    f"/api/v1/tenant/users/exports/{export_id}/file",
                    headers=_auth(tok_ta_adm1),
                )
                assert r_dl_1.status_code == 200, r_dl_1.text
                assert r_dl_1.content[:2] == b"PK"

                # 发起人第二次下载 -> 409 EXPORT_STALE (detail.reason == "already_downloaded")
                r_dl_2 = client.get(
                    f"/api/v1/tenant/users/exports/{export_id}/file",
                    headers=_auth(tok_ta_adm1),
                )
                assert r_dl_2.status_code == 409, r_dl_2.text
                assert r_dl_2.json()["code"] == ErrorCode.EXPORT_STALE
                assert r_dl_2.json()["detail"]["reason"] == "already_downloaded"

                # 审批详情中可见 export_download 下载计数为 1
                r_exp_det = client.get(f"/api/v1/tenant/approvals/{exp_app_id}", headers=_auth(tok_ta_adm1))
                assert r_exp_det.status_code == 200
                assert r_exp_det.json()["export_download"]["download_count"] == 1
                assert r_exp_det.json()["export_download"]["max_downloads"] == 1
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_s3b_support_access_lifecycle_guard_and_boundaries(platform_admin_url: str) -> None:
    """覆盖 D1 排障授权全生命周期（进入/只读/脱敏/审计/到期/撤销/授权人停用/被授权人封禁）与 D2 排障越界拦截。"""
    t0 = datetime.now(UTC)
    now_box = [t0]

    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        settings = _make_settings(p_url, secrets.token_hex(32), generate_encryption_key())
        app = create_app(settings=settings)
        app.dependency_overrides[get_clock] = lambda: lambda: now_box[0]

        tenant_a = sample.tenants["A"]
        tenant_b = sample.tenants["B"]
        zm_acc = sample.accounts["张明"]
        _plat_id, plat_username = _find_platform_admin(p_url)

        try:
            with (
                TestClient(app, base_url="https://testserver") as client,
                TestClient(app, base_url="https://testserver") as sup_client,
            ):
                tok_ta = _login_tenant(client, username=tenant_a.initial_admin_username, tenant_id=tenant_a.tenant_id)
                tok_tb = _login_tenant(client, username=tenant_b.initial_admin_username, tenant_id=tenant_b.tenant_id)
                tok_zm = _login_tenant(client, username=zm_acc.username, tenant_id=tenant_a.tenant_id)

                # 候选平台管理员列表
                r_cand = client.get("/api/v1/tenant/support-access/candidates", headers=_auth(tok_ta))
                assert r_cand.status_code == 200, r_cand.text
                plat_admin_id = next(
                    item["account_id"] for item in r_cand.json()["items"] if item["username"] == plat_username
                )

                # ── D2: 排障越界全部被拒 ──
                # 1) 非 :read 码
                r_bad_write = client.post(
                    "/api/v1/tenant/support-access",
                    headers=_auth(tok_ta),
                    json={
                        "platform_admin_account_id": plat_admin_id,
                        "permission_codes": [USER_EMPLOYEE_EDIT],
                        "department_ids": [],
                        "max_field_level": "mask",
                        "expires_at": (t0 + timedelta(hours=2)).isoformat(),
                        "reason": "禁止写权限",
                    },
                )
                assert r_bad_write.status_code == 422

                # 2) 授权管理类 :read 码（role / approval / support）
                for forbidden_code in (ROLE_ROLE_READ, APPROVAL_REQUEST_READ, SUPPORT_ACCESS_READ):
                    r_bad_auth = client.post(
                        "/api/v1/tenant/support-access",
                        headers=_auth(tok_ta),
                        json={
                            "platform_admin_account_id": plat_admin_id,
                            "permission_codes": [forbidden_code],
                            "department_ids": [],
                            "max_field_level": "mask",
                            "expires_at": (t0 + timedelta(hours=2)).isoformat(),
                            "reason": "禁止授权管理类码",
                        },
                    )
                    assert r_bad_auth.status_code == 422, f"{forbidden_code} should be rejected"

                # 3) 超出 support_access.max_hours（默认 24h）
                r_bad_ttl = client.post(
                    "/api/v1/tenant/support-access",
                    headers=_auth(tok_ta),
                    json={
                        "platform_admin_account_id": plat_admin_id,
                        "permission_codes": [USER_EMPLOYEE_READ],
                        "department_ids": [],
                        "max_field_level": "mask",
                        "expires_at": (t0 + timedelta(hours=25)).isoformat(),
                        "reason": "超时长",
                    },
                )
                assert r_bad_ttl.status_code == 422

                # 4) 给非平台管理员账号
                r_bad_target = client.post(
                    "/api/v1/tenant/support-access",
                    headers=_auth(tok_ta),
                    json={
                        "platform_admin_account_id": str(zm_acc.account_id),
                        "permission_codes": [USER_EMPLOYEE_READ],
                        "department_ids": [],
                        "max_field_level": "mask",
                        "expires_at": (t0 + timedelta(hours=2)).isoformat(),
                        "reason": "目标非平台管理员",
                    },
                )
                assert r_bad_target.status_code == 422

                # 5) 非平台管理员调 listMySupportAccessGrants -> 403 PERMISSION_DENIED
                r_my_deny = client.get("/api/v1/platform/support-access", headers=_auth(tok_zm))
                assert r_my_deny.status_code == 403
                assert r_my_deny.json()["code"] == ErrorCode.PERMISSION_DENIED

                # ── D1: 创建合法排障授权 -> 进入排障会话 -> 只读/脱敏/写拒/审计/到期/撤销/授权人停用/被授权人封禁 ──
                r_grant1 = client.post(
                    "/api/v1/tenant/support-access",
                    headers=_auth(tok_ta),
                    json={
                        "platform_admin_account_id": plat_admin_id,
                        "permission_codes": [USER_EMPLOYEE_READ],
                        "department_ids": [str(tenant_a.departments["sales_1"])],
                        "max_field_level": "mask",
                        "expires_at": (t0 + timedelta(minutes=5)).isoformat(),
                        "reason": "排查销售一部员工列表异常",
                    },
                )
                assert r_grant1.status_code == 201, r_grant1.text
                grant1_id = r_grant1.json()["grant_id"]
                assert r_grant1.json()["status"] == "active"

                # 租户 B 访问租户 A 排障授权（撤销）-> 404 NOT_FOUND
                r_iso_revoke = client.post(
                    f"/api/v1/tenant/support-access/{grant1_id}/revoke",
                    headers=_auth(tok_tb),
                    json={"reason": "跨租户越权撤销"},
                )
                assert r_iso_revoke.status_code == 404
                assert r_iso_revoke.json()["code"] == ErrorCode.NOT_FOUND

                # 平台管理员查询本人可用排障授权并进入排障会话
                r_sup_login = sup_client.post(
                    "/api/v1/session/login",
                    json={"login": plat_username, "password": GOLDEN_ACCOUNT_PASSWORD},
                )
                assert r_sup_login.status_code == 200
                sup_base_tok = str(r_sup_login.json()["access_token"])

                r_my_grants = sup_client.get("/api/v1/platform/support-access", headers=_auth(sup_base_tok))
                assert r_my_grants.status_code == 200, r_my_grants.text
                assert any(item["grant_id"] == grant1_id for item in r_my_grants.json()["items"])

                r_enter_sup = sup_client.post(
                    "/api/v1/session/support",
                    headers=_auth(sup_base_tok),
                    json={"grant_id": grant1_id},
                )
                assert r_enter_sup.status_code == 200, r_enter_sup.text
                assert r_enter_sup.json()["session_type"] == "tenant"
                assert r_enter_sup.json()["tenant_id"] == str(tenant_a.tenant_id)
                assert r_enter_sup.json()["support_grant_id"] == grant1_id
                tok_sup = str(r_enter_sup.json()["access_token"])

                # getCurrentSession 返回 support 元数据且权限与菜单仅限已授出的 user:employee:read
                r_me_sup = sup_client.get("/api/v1/session/me", headers=_auth(tok_sup))
                assert r_me_sup.status_code == 200, r_me_sup.text
                assert r_me_sup.json()["support"]["grant_id"] == grant1_id
                assert r_me_sup.json()["support"]["tenant_name"] == tenant_a.name
                assert r_me_sup.json()["permissions"] == [USER_EMPLOYEE_READ]
                assert [m["key"] for m in r_me_sup.json()["menus"]] == ["tenant.users.employees"]

                # 只读接口可用，手机号最高 mask（不含明文），且仅限 sales_1 域内员工
                r_emp_list = sup_client.get("/api/v1/tenant/users/employees", headers=_auth(tok_sup))
                assert r_emp_list.status_code == 200, r_emp_list.text
                items = r_emp_list.json()["items"]
                assert len(items) >= 1
                for emp in items:
                    if emp["phone"]:
                        assert "****" in emp["phone"], f"手机号未按 mask 封顶：{emp['phone']}"

                # 排障会话调用写接口 -> 403 PERMISSION_DENIED
                r_write_deny = sup_client.post(
                    "/api/v1/tenant/users/employees",
                    headers=_auth(tok_sup),
                    json={},
                )
                assert r_write_deny.status_code == 403
                assert r_write_deny.json()["code"] == ErrorCode.PERMISSION_DENIED

                # 排障会话期间刷新令牌正常保持 support_grant_id
                r_sup_ref = sup_client.post(
                    "/api/v1/session/refresh",
                    headers={"X-Requested-With": "XMLHttpRequest"},
                )
                assert r_sup_ref.status_code == 200, r_sup_ref.text
                assert r_sup_ref.json()["support_grant_id"] == grant1_id
                tok_sup = str(r_sup_ref.json()["access_token"])

                # 核验租户审计含 support_access.entered 与每次请求一条 support_access.request
                async def _assert_support_audits() -> None:
                    eng = create_platform_engine(p_url)
                    fac = create_platform_session_factory(eng)
                    pool = TenantEnginePool()
                    try:
                        async with (
                            fac() as p_s,
                            open_tenant_session(tenant_a.tenant_id, platform_session=p_s, engine_pool=pool) as t_s,
                        ):
                            evs = list(
                                (
                                    await t_s.execute(
                                        select(TenantAuditEvent).where(
                                            TenantAuditEvent.action.in_(
                                                (
                                                    TenantAuditAction.SUPPORT_ACCESS_ENTERED.value,
                                                    TenantAuditAction.SUPPORT_ACCESS_REQUEST.value,
                                                )
                                            )
                                        )
                                    )
                                )
                                .scalars()
                                .all()
                            )
                            entered = [e for e in evs if e.action == TenantAuditAction.SUPPORT_ACCESS_ENTERED.value]
                            reqs = [e for e in evs if e.action == TenantAuditAction.SUPPORT_ACCESS_REQUEST.value]
                            assert len(entered) >= 1
                            assert len(reqs) >= 2
                            for ev in reqs:
                                assert str(ev.actor_account_id) == plat_admin_id
                                assert ev.actor_employee_id is None
                                assert (ev.detail or {}).get("support_grant_id") == grant1_id
                    finally:
                        await pool.dispose_all()
                        await eng.dispose()

                asyncio.run(_assert_support_audits())

                # 时钟推过到期（5m+1s，访问令牌仍有效）-> 下一请求立即 TENANT_UNAVAILABLE (support_access_ended)
                now_box[0] = t0 + timedelta(minutes=5, seconds=1)
                r_expired_req = sup_client.get("/api/v1/tenant/users/employees", headers=_auth(tok_sup))
                assert r_expired_req.status_code == 403, r_expired_req.text
                assert r_expired_req.json()["code"] == ErrorCode.TENANT_UNAVAILABLE
                assert r_expired_req.json()["detail"]["reason"] == "support_access_ended"

                # ── 撤销授权 -> 关联排障会话立即 AUTH_SESSION_REVOKED ──
                tok_ta = _login_tenant(client, username=tenant_a.initial_admin_username, tenant_id=tenant_a.tenant_id)
                r_grant2 = client.post(
                    "/api/v1/tenant/support-access",
                    headers=_auth(tok_ta),
                    json={
                        "platform_admin_account_id": plat_admin_id,
                        "permission_codes": [USER_EMPLOYEE_READ],
                        "department_ids": [],
                        "max_field_level": "hide",
                        "expires_at": (now_box[0] + timedelta(hours=2)).isoformat(),
                        "reason": "撤销测试",
                    },
                )
                assert r_grant2.status_code == 201
                grant2_id = r_grant2.json()["grant_id"]

                sup_client.cookies.clear()
                r_sup2_login = sup_client.post(
                    "/api/v1/session/login",
                    json={"login": plat_username, "password": GOLDEN_ACCOUNT_PASSWORD},
                )
                r_sup2_enter = sup_client.post(
                    "/api/v1/session/support",
                    headers=_auth(r_sup2_login.json()["access_token"]),
                    json={"grant_id": grant2_id},
                )
                assert r_sup2_enter.status_code == 200
                tok_sup2 = str(r_sup2_enter.json()["access_token"])

                r_rev2 = client.post(
                    f"/api/v1/tenant/support-access/{grant2_id}/revoke",
                    headers=_auth(tok_ta),
                    json={"reason": "问题已定位，提前收回"},
                )
                assert r_rev2.status_code == 200
                assert r_rev2.json()["status"] == "revoked"

                r_after_rev = sup_client.get("/api/v1/tenant/users/employees", headers=_auth(tok_sup2))
                assert r_after_rev.status_code == 401
                assert r_after_rev.json()["code"] == ErrorCode.AUTH_SESSION_REVOKED

                # ── 授权人成员关系停用 -> 下一请求立即 support_access_ended；被授权人封禁 -> AUTH_SESSION_REVOKED ──
                r_grant3 = client.post(
                    "/api/v1/tenant/support-access",
                    headers=_auth(tok_ta),
                    json={
                        "platform_admin_account_id": plat_admin_id,
                        "permission_codes": [USER_EMPLOYEE_READ],
                        "department_ids": [],
                        "max_field_level": "mask",
                        "expires_at": (now_box[0] + timedelta(hours=2)).isoformat(),
                        "reason": "授权人停用与被授权人封禁失效测试",
                    },
                )
                assert r_grant3.status_code == 201
                grant3_id = r_grant3.json()["grant_id"]

                sup_client.cookies.clear()
                r_sup3_login = sup_client.post(
                    "/api/v1/session/login",
                    json={"login": plat_username, "password": GOLDEN_ACCOUNT_PASSWORD},
                )
                r_sup3_enter = sup_client.post(
                    "/api/v1/session/support",
                    headers=_auth(r_sup3_login.json()["access_token"]),
                    json={"grant_id": grant3_id},
                )
                assert r_sup3_enter.status_code == 200
                tok_sup3 = str(r_sup3_enter.json()["access_token"])

                # 停用授权人（tenant_a 初始管理员）成员关系
                async def _toggle_grantor_membership(*, active: bool) -> None:
                    eng = create_platform_engine(p_url)
                    fac = create_platform_session_factory(eng)
                    try:
                        async with fac() as p_s:
                            acc = (
                                await p_s.execute(
                                    select(PlatformAccount).where(
                                        PlatformAccount.username == tenant_a.initial_admin_username
                                    )
                                )
                            ).scalar_one()
                            mem = (
                                await p_s.execute(
                                    select(TenantMembership).where(
                                        TenantMembership.tenant_id == tenant_a.tenant_id,
                                        TenantMembership.account_id == acc.id,
                                    )
                                )
                            ).scalar_one()
                            mem.status = TenantMembershipStatus.ACTIVE if active else TenantMembershipStatus.DISABLED
                            await p_s.commit()
                    finally:
                        await eng.dispose()

                asyncio.run(_toggle_grantor_membership(active=False))
                r_grantor_off = sup_client.get("/api/v1/tenant/users/employees", headers=_auth(tok_sup3))
                assert r_grantor_off.status_code == 403
                assert r_grantor_off.json()["code"] == ErrorCode.TENANT_UNAVAILABLE
                assert r_grantor_off.json()["detail"]["reason"] == "support_access_ended"

                # 恢复授权人，再封禁被授权平台管理员 -> 下一请求 AUTH_SESSION_REVOKED
                asyncio.run(_toggle_grantor_membership(active=True))

                async def _ban_plat_admin() -> None:
                    eng = create_platform_engine(p_url)
                    fac = create_platform_session_factory(eng)
                    try:
                        async with fac() as p_s:
                            acc = await p_s.get(PlatformAccount, UUID(plat_admin_id))
                            assert acc is not None
                            acc.status = PlatformAccountStatus.BANNED
                            acc.banned_at = now_box[0]
                            await p_s.commit()
                    finally:
                        await eng.dispose()

                asyncio.run(_ban_plat_admin())
                r_admin_banned = sup_client.get("/api/v1/tenant/users/employees", headers=_auth(tok_sup3))
                assert r_admin_banned.status_code == 401
                assert r_admin_banned.json()["code"] == ErrorCode.AUTH_SESSION_REVOKED
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))
