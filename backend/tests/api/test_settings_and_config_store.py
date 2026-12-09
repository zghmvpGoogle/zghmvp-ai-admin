"""系统参数配置底座、单向收紧、主密钥加密与跨实例刷新集成测试（#95 A1–A6 / B1–B4 / C1–C2）。"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import secrets
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select, text

import app.cli as app_cli
import app.modules.tenants.service as tenants_service
import app.tasks.worker as tasks_worker
from app.auth.permissions import (
    PLATFORM_SETTING_READ,
    PLATFORM_SETTING_UPDATE,
    SETTING_CONFIG_READ,
    SETTING_CONFIG_UPDATE,
    USER_EMPLOYEE_EXPORT,
    USER_EMPLOYEE_READ,
    PermissionScope,
    list_permission_codes,
)
from app.core.config_registry import (
    CONFIG_CALIBRATION_INTERVAL_SECONDS_KEY,
    EXPORT_SYNC_MAX_ROWS_KEY,
    MONITORING_SERVER_DSN_KEY,
    PASSWORD_MIN_LENGTH_KEY,
    SESSION_ABSOLUTE_TIMEOUT_SECONDS_KEY,
    SESSION_IDLE_TIMEOUT_SECONDS_KEY,
    WATERMARK_ENABLED_KEY,
    WATERMARK_TEMPLATE_KEY,
)
from app.core.config_store import (
    ConfigChangeAction,
    ConfigChangeInput,
    ConfigLoadError,
    ConfigStore,
)
from app.core.errors import AppError, ErrorCode
from app.core.platform_listener import ListenerState
from app.core.secret_box import SecretBox, build_secret_aad, generate_encryption_key
from app.core.security import hash_password
from app.core.settings import AppEnv, Settings
from app.db.platform.accounts import (
    PlatformAccount,
    PlatformAdmin,
    PlatformAdminStatus,
)
from app.db.platform.audit import AuditAction, PlatformAuditLog
from app.db.platform.auth_sessions import ServerSession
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


def _wait_until(predicate: Callable[[], bool], *, timeout: float = 5.0, interval: float = 0.02) -> None:
    deadline = time.monotonic() + timeout
    while True:
        if predicate():
            return
        if time.monotonic() >= deadline:
            raise AssertionError(f"等待条件超时（>{timeout}s）")
        time.sleep(interval)


def _login_platform(client: TestClient, *, username: str, password: str) -> str:
    client.cookies.clear()
    r_login = client.post("/api/v1/session/login", json={"login": username, "password": password})
    assert r_login.status_code == 200, r_login.text
    pending = str(r_login.json()["access_token"])
    r_enter = client.post("/api/v1/session/platform", headers=_auth(pending))
    assert r_enter.status_code == 200, r_enter.text
    return str(r_enter.json()["access_token"])


def _login_tenant(client: TestClient, *, username: str, password: str, tenant_id: UUID) -> tuple[str, str]:
    """返回 (pending_token, tenant_token)。"""
    client.cookies.clear()
    r_login = client.post("/api/v1/session/login", json={"login": username, "password": password})
    assert r_login.status_code == 200, r_login.text
    pending = str(r_login.json()["access_token"])
    r_enter = client.post(
        "/api/v1/session/tenant",
        headers=_auth(pending),
        json={"tenant_id": str(tenant_id)},
    )
    assert r_enter.status_code == 200, r_enter.text
    return pending, str(r_enter.json()["access_token"])


async def _bootstrap_platform_and_tenant(
    platform_db_url: str,
    *,
    admin_password: str,
    tenant_admin_password: str,
    plan_permissions: list[str] | None = None,
) -> tuple[UUID, str, str, str, str]:
    """创建平台管理员并开通就绪租户（含 2 名员工）。"""
    suffix = secrets.token_hex(4)
    tenant_code = f"s4t_{suffix}"
    db_name = tenant_database_name(tenant_code)
    tenant_id = uuid4()
    attempt_id = uuid4()
    tenant_admin_username = f"tadmin_{suffix}"
    staff_username = f"staff_{suffix}"

    engine = create_platform_engine(platform_db_url)
    session_factory = create_platform_session_factory(engine)
    pool = TenantEnginePool()
    try:
        async with session_factory() as session:
            platform_admin_account = PlatformAccount(
                username="s4_superadmin",
                email="s4_superadmin@example.com",
                display_name="平台管理员",
                password_hash=hash_password(admin_password),
                password_change_required=False,
            )
            tenant_admin_account = PlatformAccount(
                username=tenant_admin_username,
                email=f"{tenant_admin_username}@example.com",
                display_name="租户管理员",
                password_hash=hash_password(tenant_admin_password),
                password_change_required=False,
            )
            staff_account = PlatformAccount(
                username=staff_username,
                email=f"{staff_username}@example.com",
                display_name="普通员工",
                password_hash=hash_password(tenant_admin_password),
                password_change_required=False,
            )
            all_tenant_perms = (
                plan_permissions
                if plan_permissions is not None
                else list(list_permission_codes(scope=PermissionScope.TENANT))
            )
            plan = Plan(
                code=f"plan_{suffix}",
                name="参数配置全量测试套餐",
                status=PlanStatus.ENABLED,
                permission_codes=all_tenant_perms,
            )
            session.add_all([platform_admin_account, tenant_admin_account, staff_account, plan])
            await session.flush()
            session.add(
                PlatformAdmin(
                    account_id=platform_admin_account.id,
                    status=PlatformAdminStatus.ENABLED,
                )
            )
            session.add(
                Tenant(
                    id=tenant_id,
                    code=tenant_code,
                    name="参数配置测试租户",
                    plan_id=plan.id,
                    lifecycle_status=TenantLifecycleStatus.PROVISIONING,
                    database_name=db_name,
                    initial_admin_account_id=tenant_admin_account.id,
                    provisioning_attempt_id=attempt_id,
                    initiated_by_account_id=platform_admin_account.id,
                )
            )
            for step_num, step_key, _title in PROVISIONING_STEPS:
                session.add(
                    TenantProvisioningStep(
                        tenant_id=tenant_id,
                        step_number=step_num,
                        step_key=ProvisioningStepKey(step_key),
                        status=ProvisioningStepStatus.PENDING,
                    )
                )
            op_id = platform_admin_account.id
            staff_acc_id = staff_account.id
            await session.commit()

        assert await tenants_service.execute_tenant_provisioning(
            platform_session_factory=session_factory,
            payload=TenantProvisionPayload(
                payload_version=1,
                tenant_id=tenant_id,
                attempt_id=attempt_id,
                initiated_by_account_id=op_id,
            ),
            engine_pool=pool,
        )

        # 添加第二名成员员工（无租户配置写权限，同时构成 2 名导出样本员工）
        async with session_factory() as session:
            session.add(
                TenantMembership(
                    account_id=staff_acc_id,
                    tenant_id=tenant_id,
                    status=TenantMembershipStatus.ACTIVE,
                )
            )
            await session.commit()

        async with (
            session_factory() as session,
            open_tenant_session(tenant_id, platform_session=session, engine_pool=pool) as tenant_session,
        ):
            root_dept = (
                await tenant_session.execute(select(Department).where(Department.parent_id.is_(None)))
            ).scalar_one()
            tenant_session.add_all(
                [
                    Employee(
                        id=uuid4(),
                        account_id=staff_acc_id,
                        employee_type=EmployeeType.MEMBER.value,
                        employee_no="EMP-0002",
                        display_name="普通员工",
                        primary_department_id=root_dept.id,
                    ),
                ]
            )
            await tenant_session.commit()

        return tenant_id, tenant_code, db_name, tenant_admin_username, staff_username
    finally:
        await pool.dispose_all()
        await dispose_all_tenant_engines()
        await engine.dispose()


def _make_settings(
    platform_db_url: str,
    *,
    signing_key: str,
    encryption_key: str,
    storage_root: Path = TEST_STORAGE_ROOT,
) -> Settings:
    return Settings(
        app_env=AppEnv.DEVELOPMENT,
        platform_database_url=SecretStr(platform_db_url),
        migration_database_url=SecretStr(platform_db_url),
        token_signing_key=SecretStr(signing_key),
        config_encryption_key=SecretStr(encryption_key),
        file_storage_root=str(storage_root),
    )


def test_settings_a1_a2_a3_a4_a5_c1_and_security_matrix(
    platform_admin_url: str,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """验收 A1–A5、C1（接口与存储层脱敏/审计）以及路由权限矩阵。"""
    storage_dir = tmp_path / "s4_exports"
    storage_dir.mkdir()
    signing_key = secrets.token_urlsafe(32)
    encryption_key = generate_encryption_key()
    admin_password = "Platform#Password1"
    tenant_admin_password = "Tenant#Password1"

    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        tenant_id, t_code, db_name, tenant_admin_username, staff_username = asyncio.run(
            _bootstrap_platform_and_tenant(
                p_url,
                admin_password=admin_password,
                tenant_admin_password=tenant_admin_password,
            )
        )
        try:
            settings = _make_settings(
                p_url,
                signing_key=signing_key,
                encryption_key=encryption_key,
                storage_root=storage_dir,
            )
            app = create_app(settings=settings, env_file=None)
            with TestClient(app) as client:
                # 1) 鉴权与会话类型边界
                assert client.get("/api/v1/platform/settings").status_code == 401
                assert client.get("/api/v1/tenant/settings").status_code == 401

                platform_token = _login_platform(client, username="s4_superadmin", password=admin_password)
                # 平台会话访问租户系统参数 -> 403
                assert client.get("/api/v1/tenant/settings", headers=_auth(platform_token)).status_code == 403

                # 先测待选租户会话 getCurrentSession.display 为 null
                client.cookies.clear()
                r_pending_login = client.post(
                    "/api/v1/session/login",
                    json={"login": tenant_admin_username, "password": tenant_admin_password},
                )
                assert r_pending_login.status_code == 200
                r_pending_me = client.get(
                    "/api/v1/session/me",
                    headers=_auth(str(r_pending_login.json()["access_token"])),
                )
                assert r_pending_me.status_code == 200
                assert r_pending_me.json()["display"] is None

                _, tenant_token = _login_tenant(
                    client,
                    username=tenant_admin_username,
                    password=tenant_admin_password,
                    tenant_id=tenant_id,
                )
                # 租户会话访问平台系统参数 -> 403
                assert client.get("/api/v1/platform/settings", headers=_auth(tenant_token)).status_code == 403
                # 普通租户成员无 setting:config:read/update 权限 -> 403
                _, staff_token = _login_tenant(
                    client,
                    username=staff_username,
                    password=tenant_admin_password,
                    tenant_id=tenant_id,
                )
                assert client.get("/api/v1/tenant/settings", headers=_auth(staff_token)).status_code == 403
                assert (
                    client.put(
                        "/api/v1/tenant/settings",
                        headers=_auth(staff_token),
                        json={"expected_version": 1, "changes": []},
                    ).status_code
                    == 403
                )

                # 2) 读取平台初始配置（版本 1）
                r_plat_get = client.get("/api/v1/platform/settings", headers=_auth(platform_token))
                assert r_plat_get.status_code == 200, r_plat_get.text
                plat_body = r_plat_get.json()
                assert plat_body["config_version"] == 1
                plat_items = {item["key"]: item for item in plat_body["items"]}
                assert plat_items[SESSION_IDLE_TIMEOUT_SECONDS_KEY]["value"] == 28800
                assert plat_items[EXPORT_SYNC_MAX_ROWS_KEY]["value"] == 2000
                assert plat_items[MONITORING_SERVER_DSN_KEY]["value"] is None
                assert plat_items[MONITORING_SERVER_DSN_KEY]["secret"] == {"configured": False, "last4": None}
                plat_v1 = 1

                # 3) A1: 租户将 idle_timeout 或 export.sync_max_rows 设为大于平台值 -> config_not_stricter
                r_ten_get = client.get("/api/v1/tenant/settings", headers=_auth(tenant_token))
                assert r_ten_get.status_code == 200, r_ten_get.text
                ten_v1 = r_ten_get.json()["config_version"]
                assert ten_v1 == 1

                r_a1 = client.put(
                    "/api/v1/tenant/settings",
                    headers=_auth(tenant_token),
                    json={
                        "expected_version": ten_v1,
                        "changes": [
                            {"key": SESSION_IDLE_TIMEOUT_SECONDS_KEY, "action": "set", "value": 36000},
                            {"key": EXPORT_SYNC_MAX_ROWS_KEY, "action": "set", "value": 3000},
                        ],
                    },
                )
                assert r_a1.status_code == 422, r_a1.text
                a1_body = r_a1.json()
                assert a1_body["code"] == ErrorCode.VALIDATION_FAILED.value
                a1_fields = a1_body["detail"]["fields"]
                assert len(a1_fields) == 2
                assert a1_fields[0]["code"] == "config_not_stricter"
                assert a1_fields[0]["loc"] == ["body", "changes", 0, "value"]
                assert a1_fields[1]["code"] == "config_not_stricter"
                assert a1_fields[1]["loc"] == ["body", "changes", 1, "value"]
                assert client.get("/api/v1/tenant/settings", headers=_auth(tenant_token)).json()["config_version"] == 1

                # 4) A4: 租户写仅平台级项、未登记键、越界、格式不符、同批重复键
                r_a4_basic = client.put(
                    "/api/v1/tenant/settings",
                    headers=_auth(tenant_token),
                    json={
                        "expected_version": 1,
                        "changes": [
                            {"key": PASSWORD_MIN_LENGTH_KEY, "action": "set", "value": 12},
                            {"key": "unknown.nonexistent_key", "action": "set", "value": 1},
                            {"key": EXPORT_SYNC_MAX_ROWS_KEY, "action": "set", "value": 0},
                            {"key": WATERMARK_TEMPLATE_KEY, "action": "set", "value": "{tenant_name} {bad_var}"},
                            {"key": EXPORT_SYNC_MAX_ROWS_KEY, "action": "set", "value": 10},
                        ],
                    },
                )
                assert r_a4_basic.status_code == 422, r_a4_basic.text
                a4_codes = {f["code"] for f in r_a4_basic.json()["detail"]["fields"]}
                assert {
                    "config_not_overridable",
                    "config_unknown",
                    "config_out_of_range",
                    "config_pattern_mismatch",
                    "config_duplicate_key",
                }.issubset(a4_codes)

                # A4 跨项冲突：idle_timeout_seconds > absolute_timeout_seconds
                r_a4_cross = client.put(
                    "/api/v1/tenant/settings",
                    headers=_auth(tenant_token),
                    json={
                        "expected_version": 1,
                        "changes": [
                            {"key": SESSION_ABSOLUTE_TIMEOUT_SECONDS_KEY, "action": "set", "value": 7200},
                            {"key": SESSION_IDLE_TIMEOUT_SECONDS_KEY, "action": "set", "value": 7200},
                        ],
                    },
                )
                assert r_a4_cross.status_code == 200, r_a4_cross.text
                ten_v2 = r_a4_cross.json()["config_version"]
                assert ten_v2 == 2
                r_a4_cross_fail = client.put(
                    "/api/v1/tenant/settings",
                    headers=_auth(tenant_token),
                    json={
                        "expected_version": ten_v2,
                        "changes": [
                            {"key": SESSION_ABSOLUTE_TIMEOUT_SECONDS_KEY, "action": "set", "value": 3600},
                        ],
                    },
                )
                assert r_a4_cross_fail.status_code == 422, r_a4_cross_fail.text
                assert r_a4_cross_fail.json()["detail"]["fields"][0]["code"] == "config_cross_rule"
                assert (
                    client.get("/api/v1/tenant/settings", headers=_auth(tenant_token)).json()["config_version"]
                    == ten_v2
                )

                # 5) A2: 租户收紧 idle_timeout=1800 与 export.sync_max_rows=100 -> 空闲到期按 1800s，导出分界按 100 行
                r_a2 = client.put(
                    "/api/v1/tenant/settings",
                    headers=_auth(tenant_token),
                    json={
                        "expected_version": ten_v2,
                        "changes": [
                            {"key": SESSION_IDLE_TIMEOUT_SECONDS_KEY, "action": "set", "value": 1800},
                            {"key": EXPORT_SYNC_MAX_ROWS_KEY, "action": "set", "value": 100},
                        ],
                    },
                )
                assert r_a2.status_code == 200, r_a2.text
                ten_v3 = r_a2.json()["config_version"]
                assert ten_v3 == 3

                before_enter = datetime.now(UTC)
                _, fresh_tenant_token = _login_tenant(
                    client,
                    username=tenant_admin_username,
                    password=tenant_admin_password,
                    tenant_id=tenant_id,
                )

                async def _read_latest_tenant_session_idle_delta() -> float:
                    eng = create_platform_engine(p_url)
                    sf = create_platform_session_factory(eng)
                    try:
                        async with sf() as s:
                            row = (
                                await s.execute(
                                    select(ServerSession)
                                    .where(ServerSession.current_tenant_id == tenant_id)
                                    .order_by(ServerSession.created_at.desc())
                                    .limit(1)
                                )
                            ).scalar_one()
                            return (row.idle_expires_at - before_enter).total_seconds()
                    finally:
                        await eng.dispose()

                idle_delta = asyncio.run(_read_latest_tenant_session_idle_delta())
                assert 1750 <= idle_delta <= 1820, f"预期租户空闲超时约 1800s，实际 {idle_delta}s"

                # 补齐到 101 名员工（> 100 行）验证导出自动走异步模式，放宽至 150 后走同步模式
                async def _seed_extra_employees(extra_count: int) -> None:
                    eng = create_platform_engine(p_url)
                    sf = create_platform_session_factory(eng)
                    try:
                        async with sf() as ps:
                            extra_accounts = [
                                PlatformAccount(
                                    username=f"exp_emp_{idx}_{secrets.token_hex(3)}",
                                    email=f"exp_emp_{idx}_{secrets.token_hex(3)}@example.com",
                                    display_name=f"导出员工{idx}",
                                    password_hash=hash_password(tenant_admin_password),
                                    password_change_required=False,
                                )
                                for idx in range(extra_count)
                            ]
                            ps.add_all(extra_accounts)
                            await ps.flush()
                            ps.add_all(
                                [
                                    TenantMembership(
                                        account_id=acc.id,
                                        tenant_id=tenant_id,
                                        status=TenantMembershipStatus.ACTIVE,
                                    )
                                    for acc in extra_accounts
                                ]
                            )
                            acc_ids = [acc.id for acc in extra_accounts]
                            await ps.commit()

                        async with (
                            sf() as ps,
                            open_tenant_session(tenant_id, platform_session=ps) as ts,
                        ):
                            root_dept_id = (
                                await ts.execute(select(Department.id).where(Department.parent_id.is_(None)))
                            ).scalar_one()
                            ts.add_all(
                                [
                                    Employee(
                                        id=uuid4(),
                                        account_id=aid,
                                        employee_type=EmployeeType.MEMBER.value,
                                        employee_no=f"EX-{idx:04d}",
                                        display_name=f"导出员工{idx}",
                                        primary_department_id=root_dept_id,
                                    )
                                    for idx, aid in enumerate(acc_ids, start=1)
                                ]
                            )
                            await ts.commit()
                    finally:
                        await dispose_all_tenant_engines()
                        await eng.dispose()

                asyncio.run(_seed_extra_employees(99))  # 原有 2 人 + 99 人 = 101 人

                r_exp_async = client.post(
                    "/api/v1/tenant/users/exports",
                    headers=_auth(fresh_tenant_token),
                    json={"scope": "all_filtered", "query": {"page": 1, "page_size": 50}},
                )
                assert r_exp_async.status_code == 202, r_exp_async.text
                assert r_exp_async.json()["status"] == "queued"

                # 将 sync_max_rows 放宽至 150（<= 平台 2000）-> 101 名员工导出走同步模式
                r_a2_sync = client.put(
                    "/api/v1/tenant/settings",
                    headers=_auth(fresh_tenant_token),
                    json={
                        "expected_version": ten_v3,
                        "changes": [{"key": EXPORT_SYNC_MAX_ROWS_KEY, "action": "set", "value": 150}],
                    },
                )
                assert r_a2_sync.status_code == 200
                ten_v4 = r_a2_sync.json()["config_version"]

                r_exp_sync = client.post(
                    "/api/v1/tenant/users/exports",
                    headers=_auth(fresh_tenant_token),
                    json={"scope": "all_filtered", "query": {"page": 1, "page_size": 50}},
                )
                assert r_exp_sync.status_code == 201, r_exp_sync.text
                assert r_exp_sync.json()["status"] == "ready"

                # 6) A3: 平台随后将 session.idle_timeout_seconds 收紧到 1200（严于租户覆盖 1800）
                r_plat_tighten = client.put(
                    "/api/v1/platform/settings",
                    headers=_auth(platform_token),
                    json={
                        "expected_version": plat_v1,
                        "changes": [{"key": SESSION_IDLE_TIMEOUT_SECONDS_KEY, "action": "set", "value": 1200}],
                    },
                )
                assert r_plat_tighten.status_code == 200, r_plat_tighten.text
                plat_v2 = r_plat_tighten.json()["config_version"]
                assert plat_v2 == 2

                r_ten_after_a3 = client.get("/api/v1/tenant/settings", headers=_auth(fresh_tenant_token))
                assert r_ten_after_a3.status_code == 200
                a3_item = {i["key"]: i for i in r_ten_after_a3.json()["items"]}[SESSION_IDLE_TIMEOUT_SECONDS_KEY]
                assert a3_item["platform_value"] == 1200
                assert a3_item["override_value"] == 1800
                assert a3_item["effective_value"] == 1200
                assert a3_item["override_effective"] is False

                # 7) A5: 水印单向收紧 + 模板渲染 + 禁用占位符拒绝（平台默认 watermark.enabled=True）
                ten_wm_item = {
                    i["key"]: i
                    for i in client.get("/api/v1/tenant/settings", headers=_auth(fresh_tenant_token)).json()["items"]
                }[WATERMARK_ENABLED_KEY]
                assert ten_wm_item["locked"] is True
                assert ten_wm_item["effective_value"] is True

                r_wm_ten_off = client.put(
                    "/api/v1/tenant/settings",
                    headers=_auth(fresh_tenant_token),
                    json={
                        "expected_version": ten_v4,
                        "changes": [{"key": WATERMARK_ENABLED_KEY, "action": "set", "value": False}],
                    },
                )
                assert r_wm_ten_off.status_code == 422
                assert r_wm_ten_off.json()["detail"]["fields"][0]["code"] == "config_not_stricter"

                r_wm_plat_off = client.put(
                    "/api/v1/platform/settings",
                    headers=_auth(platform_token),
                    json={
                        "expected_version": plat_v2,
                        "changes": [{"key": WATERMARK_ENABLED_KEY, "action": "set", "value": False}],
                    },
                )
                assert r_wm_plat_off.status_code == 200
                plat_v4 = r_wm_plat_off.json()["config_version"]

                r_wm_bad_tpl = client.put(
                    "/api/v1/tenant/settings",
                    headers=_auth(fresh_tenant_token),
                    json={
                        "expected_version": ten_v4,
                        "changes": [{"key": WATERMARK_TEMPLATE_KEY, "action": "set", "value": "{tenant_name}"}],
                    },
                )
                assert r_wm_bad_tpl.status_code == 422
                assert r_wm_bad_tpl.json()["detail"]["fields"][0]["code"] == "config_pattern_mismatch"

                r_wm_ten_on = client.put(
                    "/api/v1/tenant/settings",
                    headers=_auth(fresh_tenant_token),
                    json={
                        "expected_version": ten_v4,
                        "changes": [
                            {"key": WATERMARK_ENABLED_KEY, "action": "set", "value": True},
                            {"key": WATERMARK_TEMPLATE_KEY, "action": "set", "value": "{tenant_name}|{display_name}"},
                        ],
                    },
                )
                assert r_wm_ten_on.status_code == 200, r_wm_ten_on.text
                r_me = client.get("/api/v1/session/me", headers=_auth(fresh_tenant_token))
                assert r_me.status_code == 200
                wm = r_me.json()["display"]["watermark"]
                assert wm["enabled"] is True
                assert wm["text"] == "参数配置测试租户|租户管理员"

                # 8) C1: 敏感项加密存储、末四位脱敏回显、查看/修改审计与零明文日志
                secret_canary = "https://canary_dsn_secret_key_xyz@sentry.example.invalid/9876"
                caplog.clear()
                caplog.set_level(logging.DEBUG)

                r_sec_set = client.put(
                    "/api/v1/platform/settings",
                    headers=_auth(platform_token),
                    json={
                        "expected_version": plat_v4,
                        "changes": [
                            {
                                "key": MONITORING_SERVER_DSN_KEY,
                                "action": "set_secret",
                                "secret": secret_canary,
                            }
                        ],
                    },
                )
                assert r_sec_set.status_code == 200, r_sec_set.text
                assert secret_canary not in r_sec_set.text
                plat_v5 = r_sec_set.json()["config_version"]
                sec_item = {i["key"]: i for i in r_sec_set.json()["items"]}[MONITORING_SERVER_DSN_KEY]
                assert sec_item["value"] is None
                assert sec_item["secret"] == {"configured": True, "last4": "9876"}

                # 查看一次触发 platform_setting.sensitive_viewed
                r_sec_get = client.get("/api/v1/platform/settings", headers=_auth(platform_token))
                assert r_sec_get.status_code == 200
                assert secret_canary not in r_sec_get.text

                async def _verify_c1_db_and_audit() -> None:
                    eng = create_platform_engine(p_url)
                    sf = create_platform_session_factory(eng)
                    try:
                        async with sf() as s:
                            raw_row = (
                                await s.execute(
                                    text(
                                        "SELECT value_json, secret_ciphertext, secret_last4 "
                                        "FROM platform_config_values WHERE key = :k"
                                    ),
                                    {"k": MONITORING_SERVER_DSN_KEY},
                                )
                            ).one()
                            assert raw_row[0] is None
                            ct: bytes = bytes(raw_row[1])
                            assert b"canary_dsn_secret_key_xyz" not in ct
                            assert raw_row[2] == "9876"
                            box = SecretBox(encryption_key)
                            decrypted = box.decrypt(
                                ct,
                                aad=build_secret_aad(scope="platform", key=MONITORING_SERVER_DSN_KEY),
                            )
                            assert decrypted == secret_canary

                            audits = (
                                (
                                    await s.execute(
                                        select(PlatformAuditLog).where(
                                            PlatformAuditLog.action.in_(
                                                [
                                                    AuditAction.PLATFORM_SETTING_UPDATED,
                                                    AuditAction.PLATFORM_SETTING_SENSITIVE_VIEWED,
                                                ]
                                            )
                                        )
                                    )
                                )
                                .scalars()
                                .all()
                            )
                            actions = {a.action for a in audits}
                            assert AuditAction.PLATFORM_SETTING_UPDATED in actions
                            assert AuditAction.PLATFORM_SETTING_SENSITIVE_VIEWED in actions
                            for a in audits:
                                serialized = json.dumps(a.detail, ensure_ascii=False)
                                assert secret_canary not in serialized
                                assert "canary_dsn_secret_key_xyz" not in serialized
                            viewed = [a for a in audits if a.action == AuditAction.PLATFORM_SETTING_SENSITIVE_VIEWED][
                                -1
                            ]
                            assert json.loads(str(viewed.detail["keys"])) == [MONITORING_SERVER_DSN_KEY]
                    finally:
                        await eng.dispose()

                asyncio.run(_verify_c1_db_and_audit())
                assert secret_canary not in caplog.text
                assert "canary_dsn_secret_key_xyz" not in caplog.text

                # 清除敏感项
                r_sec_clear = client.put(
                    "/api/v1/platform/settings",
                    headers=_auth(platform_token),
                    json={
                        "expected_version": plat_v5,
                        "changes": [{"key": MONITORING_SERVER_DSN_KEY, "action": "clear_secret"}],
                    },
                )
                assert r_sec_clear.status_code == 200
                sec_cleared = {i["key"]: i for i in r_sec_clear.json()["items"]}[MONITORING_SERVER_DSN_KEY]
                assert sec_cleared["secret"] == {"configured": False, "last4": None}

                async def _verify_tenant_audit() -> None:
                    eng = create_platform_engine(p_url)
                    sf = create_platform_session_factory(eng)
                    try:
                        async with (
                            sf() as s,
                            open_tenant_session(tenant_id, platform_session=s) as ts,
                        ):
                            events = (
                                (
                                    await ts.execute(
                                        select(TenantAuditEvent).where(
                                            TenantAuditEvent.action == "tenant_setting.updated"
                                        )
                                    )
                                )
                                .scalars()
                                .all()
                            )
                            assert len(events) >= 3
                    finally:
                        await dispose_all_tenant_engines()
                        await eng.dispose()

                asyncio.run(_verify_tenant_audit())
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(drop_tenant_database(p_url, tenant_id=tenant_id, tenant_code=t_code, database_name=db_name))


def test_settings_a6_concurrent_expected_version_conflict(platform_admin_url: str) -> None:
    """验收 A6：同 expected_version 并发保存，恰一个成功，另一个 OBJECT_VERSION_CONFLICT 且含 current_version。"""
    encryption_key = generate_encryption_key()
    admin_password = "Platform#Password1"
    tenant_admin_password = "Tenant#Password1"

    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        tenant_id, t_code, db_name, _t_admin, _staff = asyncio.run(
            _bootstrap_platform_and_tenant(
                p_url,
                admin_password=admin_password,
                tenant_admin_password=tenant_admin_password,
            )
        )
        try:

            async def _run_concurrent_saves() -> None:
                engine = create_platform_engine(p_url)
                sf = create_platform_session_factory(engine)
                store = ConfigStore(platform_engine=engine, secret_box=SecretBox(encryption_key))
                try:
                    await store.load_platform_snapshot()
                    async with sf() as s:
                        actor_id = (
                            await s.execute(
                                select(PlatformAccount.id).where(PlatformAccount.username == "s4_superadmin")
                            )
                        ).scalar_one()

                    async def _plat_save(val: int) -> int | AppError:
                        async with sf() as s:
                            try:
                                res = await store.save_platform_configs(
                                    s,
                                    expected_version=1,
                                    changes=[
                                        ConfigChangeInput(
                                            key=EXPORT_SYNC_MAX_ROWS_KEY,
                                            action=ConfigChangeAction.SET,
                                            value=val,
                                        )
                                    ],
                                    actor_account_id=actor_id,
                                )
                                return res.version
                            except AppError as exc:
                                return exc

                    res_a, res_b = await asyncio.gather(_plat_save(3000), _plat_save(4000))
                    successes = [r for r in (res_a, res_b) if isinstance(r, int)]
                    errors = [r for r in (res_a, res_b) if isinstance(r, AppError)]
                    assert successes == [2]
                    assert len(errors) == 1
                    assert errors[0].code is ErrorCode.OBJECT_VERSION_CONFLICT
                    assert errors[0].detail == {"current_version": 2}

                    async with (
                        sf() as ps,
                        open_tenant_session(tenant_id, platform_session=ps) as ts,
                    ):
                        actor_emp_id = (
                            await ts.execute(
                                select(Employee.id).where(Employee.employee_type == EmployeeType.MEMBER.value).limit(1)
                            )
                        ).scalar_one()

                    async def _tenant_save(val: int) -> int | AppError:
                        async with (
                            sf() as ps,
                            open_tenant_session(tenant_id, platform_session=ps) as ts,
                        ):
                            try:
                                res = await store.save_tenant_configs(
                                    ps,
                                    ts,
                                    tenant_id=tenant_id,
                                    expected_version=1,
                                    changes=[
                                        ConfigChangeInput(
                                            key=EXPORT_SYNC_MAX_ROWS_KEY,
                                            action=ConfigChangeAction.SET,
                                            value=val,
                                        )
                                    ],
                                    actor_account_id=actor_id,
                                    actor_employee_id=actor_emp_id,
                                )
                                return res.version
                            except AppError as exc:
                                return exc

                    t_a, t_b = await asyncio.gather(_tenant_save(100), _tenant_save(200))
                    t_ok = [r for r in (t_a, t_b) if isinstance(r, int)]
                    t_err = [r for r in (t_a, t_b) if isinstance(r, AppError)]
                    assert t_ok == [2]
                    assert len(t_err) == 1
                    assert t_err[0].code is ErrorCode.OBJECT_VERSION_CONFLICT
                    assert t_err[0].detail == {"current_version": 2}
                finally:
                    await dispose_all_tenant_engines()
                    await engine.dispose()

            asyncio.run(_run_concurrent_saves())
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(drop_tenant_database(p_url, tenant_id=tenant_id, tenant_code=t_code, database_name=db_name))


def test_settings_b1_b2_b3_cross_instance_notify_disconnect_and_calibration(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """验收 B1（跨实例 NOTIFY）、B2（断线直读与重连校准）、B3（租户提交未发 NOTIFY 周期校准）。"""
    storage_dir = tmp_path / "s4_b123"
    storage_dir.mkdir()
    signing_key = secrets.token_urlsafe(32)
    encryption_key = generate_encryption_key()
    admin_password = "Platform#Password1"
    tenant_admin_password = "Tenant#Password1"

    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        tenant_id, t_code, db_name, tenant_admin_username, _staff = asyncio.run(
            _bootstrap_platform_and_tenant(
                p_url,
                admin_password=admin_password,
                tenant_admin_password=tenant_admin_password,
            )
        )
        try:
            settings = _make_settings(
                p_url,
                signing_key=signing_key,
                encryption_key=encryption_key,
                storage_root=storage_dir,
            )
            app_a = create_app(settings=settings, env_file=None)
            app_b = create_app(settings=settings, env_file=None)
            with TestClient(app_a) as client_a, TestClient(app_b) as client_b:
                _wait_until(lambda: app_a.state.platform_listener.state is ListenerState.CONNECTED)
                _wait_until(lambda: app_b.state.platform_listener.state is ListenerState.CONNECTED)

                plat_token_a = _login_platform(client_a, username="s4_superadmin", password=admin_password)
                _, ten_token_a = _login_tenant(
                    client_a,
                    username=tenant_admin_username,
                    password=tenant_admin_password,
                    tenant_id=tenant_id,
                )
                _, ten_token_b = _login_tenant(
                    client_b,
                    username=tenant_admin_username,
                    password=tenant_admin_password,
                    tenant_id=tenant_id,
                )

                r_me_b0 = client_b.get("/api/v1/session/me", headers=_auth(ten_token_b))
                assert r_me_b0.status_code == 200
                assert r_me_b0.json()["display"]["watermark"]["enabled"] is True

                # B1: A 保存平台水印关闭 + 租户导出上限=250 -> B 经 NOTIFY 收到更新
                r_a_plat = client_a.put(
                    "/api/v1/platform/settings",
                    headers=_auth(plat_token_a),
                    json={
                        "expected_version": 1,
                        "changes": [{"key": WATERMARK_ENABLED_KEY, "action": "set", "value": False}],
                    },
                )
                assert r_a_plat.status_code == 200
                r_a_ten = client_a.put(
                    "/api/v1/tenant/settings",
                    headers=_auth(ten_token_a),
                    json={
                        "expected_version": 1,
                        "changes": [{"key": EXPORT_SYNC_MAX_ROWS_KEY, "action": "set", "value": 250}],
                    },
                )
                assert r_a_ten.status_code == 200, r_a_ten.text

                _wait_until(lambda: app_b.state.config_store.platform_version == 2)
                _wait_until(
                    lambda: app_b.state.config_store.get_tenant_value(EXPORT_SYNC_MAX_ROWS_KEY, tenant_id) == 250
                )
                r_me_b1 = client_b.get("/api/v1/session/me", headers=_auth(ten_token_b))
                assert r_me_b1.status_code == 200
                assert r_me_b1.json()["display"]["watermark"]["enabled"] is False

                # B2: 终止 B 的监听后端连接，随后 A 修改平台水印为 True -> B 下次请求即见新值且重连恢复 CONNECTED
                b_app_name = app_b.state.platform_listener.application_name

                async def _terminate_b_listener() -> int:
                    eng = create_platform_engine(p_url)
                    try:
                        async with eng.connect() as conn:
                            res = await conn.execute(
                                text(
                                    "SELECT count(*) FROM ("
                                    "  SELECT pg_terminate_backend(pid) "
                                    "  FROM pg_stat_activity "
                                    "  WHERE application_name = :app_name AND pid <> pg_backend_pid()"
                                    ") t"
                                ),
                                {"app_name": b_app_name},
                            )
                            return int(res.scalar_one())
                    finally:
                        await eng.dispose()

                terminated = asyncio.run(_terminate_b_listener())
                assert terminated >= 1

                r_a_plat2 = client_a.put(
                    "/api/v1/platform/settings",
                    headers=_auth(plat_token_a),
                    json={
                        "expected_version": 2,
                        "changes": [{"key": WATERMARK_ENABLED_KEY, "action": "set", "value": True}],
                    },
                )
                assert r_a_plat2.status_code == 200

                r_me_b2 = client_b.get("/api/v1/session/me", headers=_auth(ten_token_b))
                assert r_me_b2.status_code == 200
                assert r_me_b2.json()["display"]["watermark"]["enabled"] is True
                _wait_until(
                    lambda: (
                        app_b.state.platform_listener.state is ListenerState.CONNECTED
                        and app_b.state.config_store.platform_version == 3
                    )
                )

                # B3: 模拟租户库已提交但未发 NOTIFY -> 缩短校准周期后，B 在一个周期内自动校准
                cfg_handler = app_b.state.platform_listener._handlers["config_changed"]
                object.__setattr__(cfg_handler, "get_calibration_interval", lambda: 0.15)
                if app_b.state.platform_listener._loop is not None and app_b.state.platform_listener._wake is not None:
                    app_b.state.platform_listener._loop.call_soon_threadsafe(app_b.state.platform_listener._wake.set)

                async def _silent_tenant_save() -> None:
                    eng = create_platform_engine(p_url)
                    sf = create_platform_session_factory(eng)
                    tmp_store = ConfigStore(platform_engine=eng, secret_box=SecretBox(encryption_key))
                    try:
                        await tmp_store.load_platform_snapshot()
                        async with sf() as ps:
                            actor_id = (
                                await ps.execute(
                                    select(PlatformAccount.id).where(PlatformAccount.username == "s4_superadmin")
                                )
                            ).scalar_one()
                            async with open_tenant_session(tenant_id, platform_session=ps) as ts:
                                emp_id = (
                                    await ts.execute(
                                        select(Employee.id)
                                        .where(Employee.employee_type == EmployeeType.MEMBER.value)
                                        .limit(1)
                                    )
                                ).scalar_one()
                                await tmp_store.save_tenant_configs(
                                    ps,
                                    ts,
                                    tenant_id=tenant_id,
                                    expected_version=2,
                                    changes=[
                                        ConfigChangeInput(
                                            key=EXPORT_SYNC_MAX_ROWS_KEY,
                                            action=ConfigChangeAction.SET,
                                            value=180,
                                        )
                                    ],
                                    actor_account_id=actor_id,
                                    actor_employee_id=emp_id,
                                    emit_notify=False,
                                )
                    finally:
                        await eng.dispose()

                asyncio.run(_silent_tenant_save())

                _wait_until(
                    lambda: app_b.state.config_store.get_tenant_value(EXPORT_SYNC_MAX_ROWS_KEY, tenant_id) == 180,
                    timeout=5.0,
                )
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(drop_tenant_database(p_url, tenant_id=tenant_id, tenant_code=t_code, database_name=db_name))


def test_settings_b4_and_c2_fail_fast_startup_and_wrong_key(
    platform_admin_url: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """验收 B4（库中脏值/未登记键启动三入口失败）与 C2（换主密钥读取报 INTERNAL_ERROR 且日志无明文）。"""
    signing_key = secrets.token_urlsafe(32)
    encryption_key = generate_encryption_key()
    other_encryption_key = generate_encryption_key()

    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):

        async def _insert_bad_row(key: str, val_json: object) -> None:
            eng = create_platform_engine(p_url)
            try:
                async with eng.begin() as conn:
                    await conn.execute(text("DELETE FROM platform_config_values"))
                    await conn.execute(
                        text("INSERT INTO platform_config_values (key, value_json) VALUES (:k, CAST(:v AS jsonb))"),
                        {"k": key, "v": json.dumps(val_json)},
                    )
            finally:
                await eng.dispose()

        asyncio.run(_insert_bad_row("bad.unregistered_key", 123))
        settings = _make_settings(p_url, signing_key=signing_key, encryption_key=encryption_key)

        # Web 启动失败
        app = create_app(settings=settings, env_file=None)
        with pytest.raises(ConfigLoadError, match=r"bad\.unregistered_key"), TestClient(app):
            pass

        # Worker 启动失败
        with pytest.raises(ConfigLoadError, match=r"bad\.unregistered_key"):
            asyncio.run(tasks_worker.run_worker_async(settings=settings))

        # CLI 启动失败（非 0 退出码，中文 stderr 含非法键名）
        cli_out = io.StringIO()
        cli_err = io.StringIO()
        cli_code = app_cli.main(
            ["tenants", "migrate"],
            settings=settings,
            env_file=None,
            stdout=cli_out,
            stderr=cli_err,
        )
        assert cli_code != 0
        assert "bad.unregistered_key" in cli_err.getvalue()

        # 越界值同样启动失败
        asyncio.run(_insert_bad_row(CONFIG_CALIBRATION_INTERVAL_SECONDS_KEY, 1))
        app_bad_val = create_app(settings=settings, env_file=None)
        with (
            pytest.raises(ConfigLoadError, match=r"config\.calibration_interval_seconds"),
            TestClient(app_bad_val),
        ):
            pass

        # 2) C2: 正确写入密文后，使用另一把主密钥读取 -> INTERNAL_ERROR 且日志不含明文
        canary_dsn = "https://c2_secret_canary@sentry.example.invalid/5555"
        ct = SecretBox(encryption_key).encrypt(
            canary_dsn,
            aad=build_secret_aad(scope="platform", key=MONITORING_SERVER_DSN_KEY),
        )

        async def _insert_secret_row() -> None:
            eng = create_platform_engine(p_url)
            try:
                async with eng.begin() as conn:
                    await conn.execute(text("DELETE FROM platform_config_values"))
                    await conn.execute(
                        text(
                            "INSERT INTO platform_config_values (key, secret_ciphertext, secret_last4) "
                            "VALUES (:k, :ct, :last4)"
                        ),
                        {"k": MONITORING_SERVER_DSN_KEY, "ct": ct, "last4": "5555"},
                    )
            finally:
                await eng.dispose()

        asyncio.run(_insert_secret_row())

        caplog.clear()
        caplog.set_level(logging.ERROR, logger="app.core.config_store")

        async def _read_with_wrong_key() -> None:
            eng = create_platform_engine(p_url)
            store = ConfigStore(platform_engine=eng, secret_box=SecretBox(other_encryption_key))
            try:
                await store.load_platform_snapshot()
                with pytest.raises(AppError) as exc_info:
                    store.get_value(MONITORING_SERVER_DSN_KEY)
                assert exc_info.value.code is ErrorCode.INTERNAL_ERROR
            finally:
                await eng.dispose()

        asyncio.run(_read_with_wrong_key())
        assert canary_dsn not in caplog.text
        assert "c2_secret_canary" not in caplog.text
        assert any(
            getattr(rec, "config_key", None) == MONITORING_SERVER_DSN_KEY
            and getattr(rec, "config_scope", None) == "platform"
            for rec in caplog.records
        )


def test_settings_permission_denied_when_missing_code_or_not_in_plan(platform_admin_url: str) -> None:
    """验收权限矩阵：套餐不含 setting:config:* 时租户管理员 403；需改密账号访问设置接口被拦。"""
    signing_key = secrets.token_urlsafe(32)
    encryption_key = generate_encryption_key()
    admin_password = "Platform#Password1"
    tenant_admin_password = "Tenant#Password1"

    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        tenant_id, t_code, db_name, tenant_admin_username, _staff = asyncio.run(
            _bootstrap_platform_and_tenant(
                p_url,
                admin_password=admin_password,
                tenant_admin_password=tenant_admin_password,
                plan_permissions=[USER_EMPLOYEE_READ, USER_EMPLOYEE_EXPORT],
            )
        )
        try:
            settings = _make_settings(p_url, signing_key=signing_key, encryption_key=encryption_key)
            app = create_app(settings=settings, env_file=None)
            with TestClient(app) as client:
                assert PLATFORM_SETTING_READ
                assert PLATFORM_SETTING_UPDATE
                assert SETTING_CONFIG_READ
                assert SETTING_CONFIG_UPDATE

                _, tenant_token = _login_tenant(
                    client,
                    username=tenant_admin_username,
                    password=tenant_admin_password,
                    tenant_id=tenant_id,
                )
                r_read = client.get("/api/v1/tenant/settings", headers=_auth(tenant_token))
                assert r_read.status_code == 403
                assert r_read.json()["code"] == ErrorCode.PLAN_LIMIT_EXCEEDED.value

                r_write = client.put(
                    "/api/v1/tenant/settings",
                    headers=_auth(tenant_token),
                    json={"expected_version": 1, "changes": []},
                )
                assert r_write.status_code == 403
                assert r_write.json()["code"] == ErrorCode.PLAN_LIMIT_EXCEEDED.value

                # 需改密平台管理员访问平台系统参数 -> 403 PASSWORD_CHANGE_REQUIRED
                async def _create_must_change_admin() -> None:
                    eng = create_platform_engine(p_url)
                    sf = create_platform_session_factory(eng)
                    try:
                        async with sf() as s:
                            acc = PlatformAccount(
                                username="s4_force_pwd_admin",
                                email="s4_force_pwd_admin@example.com",
                                display_name="待改密管理员",
                                password_hash=hash_password(admin_password),
                                password_change_required=True,
                            )
                            s.add(acc)
                            await s.flush()
                            s.add(PlatformAdmin(account_id=acc.id, status=PlatformAdminStatus.ENABLED))
                            await s.commit()
                    finally:
                        await eng.dispose()

                asyncio.run(_create_must_change_admin())
                r_login = client.post(
                    "/api/v1/session/login",
                    json={"login": "s4_force_pwd_admin", "password": admin_password},
                )
                assert r_login.status_code == 200
                force_tok = str(r_login.json()["access_token"])
                r_force = client.get("/api/v1/platform/settings", headers=_auth(force_tok))
                assert r_force.status_code == 403
                assert r_force.json()["code"] == ErrorCode.PASSWORD_CHANGE_REQUIRED.value
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(drop_tenant_database(p_url, tenant_id=tenant_id, tenant_code=t_code, database_name=db_name))
