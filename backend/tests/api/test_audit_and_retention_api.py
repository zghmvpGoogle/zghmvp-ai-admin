"""审计中文目录查询、脱敏导出与分区/文件留存清理端到端测试（#103 D3/D4/D5/E1 + 运维命令）。"""

import asyncio
import io
import os
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import openpyxl
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncConnection

import app.modules.audit.service as audit_service
from app.auth.permissions import AUDIT_LOG_EXPORT, AUDIT_LOG_READ
from app.auth.policy_version import PolicyChangePublisher, bump_policy_version
from app.auth.tenant_audit import TenantAuditAction
from app.cli import main as cli_main
from app.core.config_registry import (
    RETENTION_PLATFORM_AUDIT_DAYS_KEY,
    RETENTION_TENANT_AUDIT_DAYS_KEY,
)
from app.core.config_store import ConfigStore, bind_config_store
from app.core.errors import ErrorCode
from app.core.secret_box import SecretBox, generate_encryption_key
from app.core.security import hash_password
from app.core.settings import AppEnv, FileDeliveryMode, Settings
from app.db.audit_partitioning import (
    AUDIT_OWNER_ROLE,
    PLATFORM_AUDIT_PARENT,
    SHANGHAI_TZ,
    TENANT_AUDIT_ACCESS_PARENT,
    TENANT_AUDIT_OPS_PARENT,
    add_months,
    create_monthly_partition_sql,
    shanghai_month_start,
)
from app.db.platform.accounts import PlatformAccount, PlatformAdmin, PlatformAdminStatus
from app.db.platform.audit import AuditAction, AuditActorType, AuditOutcome, PlatformAuditLog
from app.db.platform.config import PlatformConfigValue
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.platform.task_dispatches import TaskDispatch
from app.db.platform.tenants import Tenant, TenantLifecycleStatus
from app.db.tenant.audit import TenantAuditActorType, TenantAuditCategory, TenantAuditEvent, TenantAuditOutcome
from app.db.tenant.config import TenantConfigOverride
from app.db.tenant.exports import ExportJob, ExportJobStatus, ExportScope
from app.db.tenant.files import FileCategory, FileStatus, StoredFile, TenantStorageUsage
from app.db.tenant.rbac import EmployeeRoleAssignment, Role, RolePermission, TenantDataScopeType
from app.main import create_app
from app.modules.audit.retention import (
    fanout_tenant_retention,
    run_platform_audit_retention,
    run_tenant_retention_sweep,
)
from app.modules.files import service as files_service
from app.modules.files.storage import StorageNamespace
from app.tasks.worker import drain_queued_tasks_once
from app.tenancy import TenantEnginePool, dispose_all_tenant_engines, open_tenant_session
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import (
    GOLDEN_ACCOUNT_PASSWORD,
    build_golden_sample,
    cleanup_golden_sample,
)


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _build_settings(db_url: str, storage_root: Path, *, enc_key: str | None = None) -> Settings:
    return Settings(
        app_env=AppEnv.TEST,
        platform_database_url=SecretStr(db_url),
        token_signing_key=SecretStr(secrets.token_hex(32)),
        file_storage_root=storage_root,
        file_delivery_mode=FileDeliveryMode.DIRECT,
        config_encryption_key=SecretStr(enc_key or generate_encryption_key()),
    )


def _login_platform(client: TestClient, *, username: str, password: str) -> str:
    client.cookies.clear()
    r_login = client.post("/api/v1/session/login", json={"login": username, "password": password})
    assert r_login.status_code == 200, r_login.text
    pending = str(r_login.json()["access_token"])
    r_enter = client.post("/api/v1/session/platform", headers=_auth(pending))
    assert r_enter.status_code == 200, r_enter.text
    return str(r_enter.json()["access_token"])


def _login_tenant(client: TestClient, *, username: str, password: str, tenant_id: UUID) -> str:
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
    return str(r_enter.json()["access_token"])


async def _create_platform_admin(db_url: str, *, username: str, password: str) -> UUID:
    eng = create_platform_engine(db_url)
    fac = create_platform_session_factory(eng)
    try:
        async with fac() as s, s.begin():
            acc = PlatformAccount(
                username=username,
                display_name="平台审计测试员",
                email=f"{username}@example.com",
                password_hash=hash_password(password),
                password_change_required=False,
            )
            s.add(acc)
            await s.flush()
            s.add(PlatformAdmin(account_id=acc.id, status=PlatformAdminStatus.ENABLED))
            return acc.id
    finally:
        await eng.dispose()


async def _prepare_partition(
    conn: AsyncConnection,
    *,
    parent_table: str,
    year: int,
    month: int,
    truncate_fn: str,
) -> str:
    """测试准备（非种子）：以属主角色创建指定历史月分区，验证留存删除逻辑。"""
    sql = create_monthly_partition_sql(parent_table, year, month, truncate_trigger_fn=truncate_fn)
    await conn.execute(text(f"GRANT {AUDIT_OWNER_ROLE} TO current_user WITH SET TRUE"))
    await conn.execute(text(sql))
    return f"{parent_table}_p{year:04d}{month:02d}"


async def _partition_exists(conn: AsyncConnection, part_name: str) -> bool:
    reg = (await conn.execute(text("SELECT to_regclass(:name)"), {"name": f"public.{part_name}"})).scalar_one()
    return reg is not None


def test_d4_d5_audit_query_masking_rbac_isolation_and_watermarked_export(
    platform_admin_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D4/D5：平台/租户审计查询、脱敏与白名单读时复核、RBAC/隔离、带水印导出及审计失败阻断。"""
    storage_root = (tmp_path / "storage").resolve()
    storage_root.mkdir(parents=True, exist_ok=True)

    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        sample = asyncio.run(build_golden_sample(db_url))
        try:
            plat_admin_user = "plat_audit_tester"
            plat_admin_id = asyncio.run(
                _create_platform_admin(db_url, username=plat_admin_user, password=GOLDEN_ACCOUNT_PASSWORD)
            )
            tenant_a = sample.tenants["A"]
            tenant_b = sample.tenants["B"]

            # 1) 准备：给租户 A 的“赵军”授予仅含 audit:log:read + audit:log:export 的“审计员”角色；
            #    并在平台库、租户 A、租户 B 分别插入含白名单外历史字段和邮箱的审计行。
            async def _setup_auditor_and_rows() -> tuple[UUID, UUID, UUID]:
                eng = create_platform_engine(db_url)
                fac = create_platform_session_factory(eng)
                pool = TenantEnginePool()
                try:
                    # 平台库：直接插入一条含邮箱与白名单外历史字段的审计行（模拟历史版本写入）
                    plat_row_id = uuid4()
                    async with fac() as ps, ps.begin():
                        ps.add(
                            PlatformAuditLog(
                                id=plat_row_id,
                                occurred_at=datetime.now(UTC) - timedelta(hours=1),
                                actor_type=AuditActorType.ACCOUNT,
                                actor_account_id=plat_admin_id,
                                action=AuditAction.PLATFORM_ADMIN_CREATED.value,
                                target_type="platform_account",
                                target_id=str(plat_admin_id),
                                outcome=AuditOutcome.ALLOWED,
                                detail={
                                    "username": "legacy_admin",
                                    "email": "secret.platform@example.com",
                                    "legacy_leaked_secret": "DO_NOT_RETURN_PLAT",
                                },
                            )
                        )

                    # 租户 A：创建审计员角色并分配给赵军，同时插入一条含邮箱与白名单外字段的租户审计行
                    tenant_a_row_id = uuid4()
                    async with (
                        fac() as ps,
                        open_tenant_session(tenant_a.tenant_id, platform_session=ps, engine_pool=pool) as ts,
                        ts.begin(),
                    ):
                        auditor_role = Role(
                            code="tenant_auditor",
                            name="租户审计员",
                            description="仅可查看与导出租户审计日志",
                            is_builtin=False,
                            data_scope_type=TenantDataScopeType.ALL,
                        )
                        ts.add(auditor_role)
                        await ts.flush()
                        ts.add(RolePermission(role_id=auditor_role.id, permission_code=AUDIT_LOG_READ))
                        ts.add(RolePermission(role_id=auditor_role.id, permission_code=AUDIT_LOG_EXPORT))
                        auditor_emp_id = sample.accounts["王芳"].employee_ids_by_tenant["A"]
                        ts.add(
                            EmployeeRoleAssignment(
                                employee_id=auditor_emp_id,
                                role_id=auditor_role.id,
                                department_id=next(iter(tenant_a.departments.values())),
                            )
                        )
                        ts.add(
                            TenantAuditEvent(
                                id=tenant_a_row_id,
                                occurred_at=datetime.now(UTC) - timedelta(minutes=30),
                                category=TenantAuditCategory.OPERATION.value,
                                actor_type=TenantAuditActorType.ACCOUNT.value,
                                actor_account_id=sample.accounts["张明"].account_id,
                                actor_employee_id=sample.accounts["张明"].employee_ids_by_tenant["A"],
                                action=TenantAuditAction.EMPLOYEE_CREATED.value,
                                target_type="employee",
                                target_id="emp_secret_a",
                                outcome=TenantAuditOutcome.ALLOWED.value,
                                detail={
                                    "employee_no": "E1001",
                                    "email": "secret.employee@example.com",
                                    "legacy_unlisted_field": "DO_NOT_RETURN_TENANT",
                                },
                            )
                        )
                        await bump_policy_version(
                            ts,
                            tenant_id=tenant_a.tenant_id,
                            publisher=PolicyChangePublisher(platform_engine=eng, cache=None),
                        )

                    # 租户 B：插入一条专属于租户 B 的审计行用于隔离校验
                    tenant_b_row_id = uuid4()
                    async with (
                        fac() as ps,
                        open_tenant_session(tenant_b.tenant_id, platform_session=ps, engine_pool=pool) as ts_b,
                        ts_b.begin(),
                    ):
                        ts_b.add(
                            TenantAuditEvent(
                                id=tenant_b_row_id,
                                occurred_at=datetime.now(UTC) - timedelta(minutes=20),
                                category=TenantAuditCategory.OPERATION.value,
                                actor_type=TenantAuditActorType.SYSTEM.value,
                                action=TenantAuditAction.RETENTION_SWEPT.value,
                                target_type="tenant_b_only_secret_target",
                                target_id="tenant-b-secret-999",
                                outcome=TenantAuditOutcome.ALLOWED.value,
                                detail={"orphan_files_deleted": 0},
                            )
                        )
                    return plat_row_id, tenant_a_row_id, tenant_b_row_id
                finally:
                    await pool.dispose_all()
                    await eng.dispose()

            plat_row_id, tenant_a_row_id, tenant_b_row_id = asyncio.run(_setup_auditor_and_rows())

            app = create_app(settings=_build_settings(db_url, storage_root))
            now = datetime.now(UTC)
            q_from = (now - timedelta(days=2)).isoformat()
            q_to = (now + timedelta(days=1)).isoformat()

            with TestClient(app, base_url="https://testserver") as client:
                plat_tok = _login_platform(client, username=plat_admin_user, password=GOLDEN_ACCOUNT_PASSWORD)
                auditor_tok = _login_tenant(
                    client,
                    username=sample.accounts["王芳"].username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                dept_mgr_tok = _login_tenant(
                    client,
                    username=sample.accounts["张明"].username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                member_tok = _login_tenant(
                    client,
                    username=sample.accounts["赵磊"].username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )

                # --- D4: 平台审计查询、中文动作列表、脱敏与读时白名单复核 ---
                r_p_acts = client.get("/api/v1/platform/audit-actions", headers=_auth(plat_tok))
                assert r_p_acts.status_code == 200
                assert any(
                    it["action"] == "platform_audit.exported" and it["label"] == "导出平台审计日志"
                    for it in r_p_acts.json()["items"]
                )

                r_p_list = client.get(
                    "/api/v1/platform/audit-logs",
                    params={
                        "occurred_from": q_from,
                        "occurred_to": q_to,
                        "action": AuditAction.PLATFORM_ADMIN_CREATED.value,
                        "outcome": "allowed",
                        "actor_type": "account",
                    },
                    headers=_auth(plat_tok),
                )
                assert r_p_list.status_code == 200, r_p_list.text
                p_items = r_p_list.json()["items"]
                target_p = next(it for it in p_items if it["id"] == str(plat_row_id))
                assert target_p["action_label"] == "新增平台管理员"
                assert target_p["actor"]["username"] == plat_admin_user
                p_detail_map = {d["key"]: d for d in target_p["detail"]}
                assert p_detail_map["email"]["value"] == "s***@example.com"
                assert p_detail_map["email"]["label"] == "邮箱地址"
                assert "legacy_leaked_secret" not in p_detail_map

                # 时间跨度超过 366 天 -> 422 audit_range_too_wide
                r_p_wide = client.get(
                    "/api/v1/platform/audit-logs",
                    params={
                        "occurred_from": (now - timedelta(days=368)).isoformat(),
                        "occurred_to": now.isoformat(),
                    },
                    headers=_auth(plat_tok),
                )
                assert r_p_wide.status_code == 422
                assert any(f["code"] == "audit_range_too_wide" for f in r_p_wide.json()["detail"]["fields"])

                # --- D4: 租户审计员可读、部门经理/普通员工 PERMISSION_DENIED、跨类会话拒绝、跨租户隔离 ---
                r_t_acts = client.get("/api/v1/tenant/audit-actions", headers=_auth(auditor_tok))
                assert r_t_acts.status_code == 200
                assert any(
                    it["action"] == "audit.exported" and it["category"] == "data_access"
                    for it in r_t_acts.json()["items"]
                )

                r_t_list = client.get(
                    "/api/v1/tenant/audit-events",
                    params={"occurred_from": q_from, "occurred_to": q_to, "category": "operation"},
                    headers=_auth(auditor_tok),
                )
                assert r_t_list.status_code == 200, r_t_list.text
                t_items = r_t_list.json()["items"]
                target_t = next(it for it in t_items if it["id"] == str(tenant_a_row_id))
                assert target_t["action_label"] == "新建员工"
                assert target_t["actor"]["username"] == sample.accounts["张明"].username
                assert target_t["actor"]["display_name"] == "张明"
                assert target_t["actor"]["employee_no"]
                t_detail_map = {d["key"]: d for d in target_t["detail"]}
                assert t_detail_map["employee_no"]["value"] == "E1001"
                assert "email" not in t_detail_map
                assert "legacy_unlisted_field" not in t_detail_map
                # 跨租户隔离：租户 A 审计员绝对查不到租户 B 记录
                assert all(it["id"] != str(tenant_b_row_id) for it in t_items)
                assert all(it["target_type"] != "tenant_b_only_secret_target" for it in t_items)

                # 部门经理与普通员工 -> 403 PERMISSION_DENIED
                for denied_tok in (dept_mgr_tok, member_tok):
                    r_den = client.get(
                        "/api/v1/tenant/audit-events",
                        params={"occurred_from": q_from, "occurred_to": q_to},
                        headers=_auth(denied_tok),
                    )
                    assert r_den.status_code == 403
                    assert r_den.json()["code"] == ErrorCode.PERMISSION_DENIED.value

                # 平台会话调租户审计 / 租户会话调平台审计 -> 403
                assert (
                    client.get(
                        "/api/v1/tenant/audit-events",
                        params={"occurred_from": q_from, "occurred_to": q_to},
                        headers=_auth(plat_tok),
                    ).status_code
                    == 403
                )
                assert (
                    client.get(
                        "/api/v1/platform/audit-logs",
                        params={"occurred_from": q_from, "occurred_to": q_to},
                        headers=_auth(auditor_tok),
                    ).status_code
                    == 403
                )

                # --- D5: 带水印同步导出（平台 + 租户）、先提交审计、超限拒导、审计写入失败阻断 ---
                r_p_exp = client.post(
                    "/api/v1/platform/audit-logs/exports",
                    json={"occurred_from": q_from, "occurred_to": q_to},
                    headers=_auth(plat_tok),
                )
                assert r_p_exp.status_code == 200, r_p_exp.text
                assert "spreadsheetml" in r_p_exp.headers["content-type"]
                wb_p = openpyxl.load_workbook(io.BytesIO(r_p_exp.content))
                ws_p = wb_p.active
                assert ws_p is not None
                assert plat_admin_user in str(ws_p["A1"].value or "")
                assert plat_admin_user in str(ws_p.oddHeader.center.text or "")
                assert plat_admin_user in str(ws_p.oddFooter.center.text or "")
                assert "DO_NOT_RETURN_PLAT" not in "\n".join(
                    str(c) for row in ws_p.iter_rows(values_only=True) for c in row if c is not None
                )

                # 平台导出返回前已提交一条 platform_audit.exported 审计
                r_p_after = client.get(
                    "/api/v1/platform/audit-logs",
                    params={
                        "occurred_from": q_from,
                        "occurred_to": (now + timedelta(days=2)).isoformat(),
                        "action": AuditAction.PLATFORM_AUDIT_EXPORTED.value,
                    },
                    headers=_auth(plat_tok),
                )
                assert r_p_after.status_code == 200
                assert r_p_after.json()["total"] >= 1

                r_t_exp = client.post(
                    "/api/v1/tenant/audit-events/exports",
                    json={"occurred_from": q_from, "occurred_to": q_to},
                    headers=_auth(auditor_tok),
                )
                assert r_t_exp.status_code == 200, r_t_exp.text
                wb_t = openpyxl.load_workbook(io.BytesIO(r_t_exp.content))
                ws_t = wb_t.active
                assert ws_t is not None
                assert tenant_a.name in str(ws_t["A1"].value or "")
                assert tenant_a.name in str(ws_t.oddHeader.center.text or "")
                assert "DO_NOT_RETURN_TENANT" not in "\n".join(
                    str(c) for row in ws_t.iter_rows(values_only=True) for c in row if c is not None
                )

                # 租户导出返回前已提交一条 data_access 审计 audit.exported
                r_t_after = client.get(
                    "/api/v1/tenant/audit-events",
                    params={
                        "occurred_from": q_from,
                        "occurred_to": (now + timedelta(days=2)).isoformat(),
                        "category": "data_access",
                        "action": TenantAuditAction.AUDIT_EXPORTED.value,
                    },
                    headers=_auth(auditor_tok),
                )
                assert r_t_after.status_code == 200
                assert r_t_after.json()["total"] >= 1

                # 超出 audit.export_max_rows -> 422 EXPORT_ROW_LIMIT_EXCEEDED
                with monkeypatch.context() as mp:
                    mp.setattr(audit_service, "_get_audit_export_max_rows", lambda **_kw: 1)
                    r_over = client.post(
                        "/api/v1/platform/audit-logs/exports",
                        json={"occurred_from": q_from, "occurred_to": (now + timedelta(days=2)).isoformat()},
                        headers=_auth(plat_tok),
                    )
                    assert r_over.status_code == 422
                    assert r_over.json()["code"] == ErrorCode.EXPORT_ROW_LIMIT_EXCEEDED.value
                    assert r_over.json()["detail"]["limit"] == 1
                    assert r_over.json()["detail"]["row_count"] > 1

                # 注入审计写入失败 -> 绝不返回文件
                async def _boom(*_args: object, **_kwargs: object) -> object:
                    raise RuntimeError("injected audit write failure")

                with monkeypatch.context() as mp:
                    mp.setattr(audit_service, "record_platform_audit", _boom)
                    mp.setattr(audit_service, "write_tenant_audit", _boom)
                    r_p_fail = client.post(
                        "/api/v1/platform/audit-logs/exports",
                        json={"occurred_from": q_from, "occurred_to": q_to},
                        headers=_auth(plat_tok),
                    )
                    assert r_p_fail.status_code == 500
                    assert "spreadsheetml" not in r_p_fail.headers.get("content-type", "")

                    r_t_fail = client.post(
                        "/api/v1/tenant/audit-events/exports",
                        json={"occurred_from": q_from, "occurred_to": q_to},
                        headers=_auth(auditor_tok),
                    )
                    assert r_t_fail.status_code == 500
                    assert "spreadsheetml" not in r_t_fail.headers.get("content-type", "")
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_d3_e1_and_cli_audit_partitions_file_retention_fanout_and_cli(
    platform_admin_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D3/E1 + 维护中租户跳过 + Procrastinate 真实 worker + CLI retention run 端到端验证。"""
    storage_root = (tmp_path / "storage").resolve()
    storage_root.mkdir(parents=True, exist_ok=True)
    enc_key = generate_encryption_key()
    monkeypatch.setenv("CONFIG_ENCRYPTION_KEY", enc_key)

    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        sample = asyncio.run(build_golden_sample(db_url))
        try:
            tenant_a = sample.tenants["A"]
            tenant_b = sample.tenants["B"]
            now = datetime.now(UTC)
            cur_ym = shanghai_month_start(now)
            ym_13m = add_months(cur_ym, -13)
            ym_11m = add_months(cur_ym, -11)

            # 1) 测试准备：为平台库和租户 A 预建历史月分区（13 个月前、11 个月前，以及 2025-02 用于 182d/6 月边界）
            #    并在租户 A 准备三类到期文件 + 24h 以上与 24h 以内的孤立磁盘文件；将租户 B 置为维护中。
            async def _prepare_d3_and_e1() -> tuple[str, str, str, UUID, Path, Path]:
                eng = create_platform_engine(db_url)
                fac = create_platform_session_factory(eng)
                pool = TenantEnginePool()
                try:
                    async with eng.begin() as p_conn:
                        p_13 = await _prepare_partition(
                            p_conn,
                            parent_table=PLATFORM_AUDIT_PARENT,
                            year=ym_13m[0],
                            month=ym_13m[1],
                            truncate_fn="prevent_platform_audit_logs_mutation",
                        )
                        p_11 = await _prepare_partition(
                            p_conn,
                            parent_table=PLATFORM_AUDIT_PARENT,
                            year=ym_11m[0],
                            month=ym_11m[1],
                            truncate_fn="prevent_platform_audit_logs_mutation",
                        )
                        p_202502 = await _prepare_partition(
                            p_conn,
                            parent_table=PLATFORM_AUDIT_PARENT,
                            year=2025,
                            month=2,
                            truncate_fn="prevent_platform_audit_logs_mutation",
                        )

                    # 租户 B 标记为维护中，验证扇出跳过
                    async with fac() as ps, ps.begin():
                        await ps.execute(
                            update(Tenant)
                            .where(Tenant.id == tenant_b.tenant_id)
                            .values(lifecycle_status=TenantLifecycleStatus.MAINTENANCE)
                        )

                    # 租户 A：建历史分区（ops & access 各 13m/11m），设置 retention.tenant_audit_days = 730
                    async with (
                        fac() as ps,
                        open_tenant_session(tenant_a.tenant_id, platform_session=ps, engine_pool=pool) as ts,
                    ):
                        t_conn = await ts.connection()
                        for parent in (TENANT_AUDIT_OPS_PARENT, TENANT_AUDIT_ACCESS_PARENT):
                            await _prepare_partition(
                                t_conn,
                                parent_table=parent,
                                year=ym_13m[0],
                                month=ym_13m[1],
                                truncate_fn="prevent_tenant_audit_events_mutation",
                            )
                            await _prepare_partition(
                                t_conn,
                                parent_table=parent,
                                year=ym_11m[0],
                                month=ym_11m[1],
                                truncate_fn="prevent_tenant_audit_events_mutation",
                            )
                        ts.add(
                            TenantConfigOverride(
                                key=RETENTION_TENANT_AUDIT_DAYS_KEY,
                                value_json=730,
                                updated_by_account_id=sample.accounts["王芳"].account_id,
                                updated_by_employee_id=sample.accounts["王芳"].employee_ids_by_tenant["A"],
                            )
                        )
                        await ts.commit()

                    # 在租户 A 中准备三类待清理文件（到期导出、超期 staged、到期 deleted）+ 孤立磁盘文件
                    store = ConfigStore(platform_engine=eng, secret_box=SecretBox(enc_key), engine_pool=pool)
                    await store.load_platform_snapshot()
                    with bind_config_store(store):
                        async with (
                            fac() as ps,
                            open_tenant_session(tenant_a.tenant_id, platform_session=ps, engine_pool=pool) as ts,
                            ts.begin(),
                        ):
                            # 1) 到期导出文件 + ExportJob
                            exp_id = uuid4()
                            exp_file, _ = await files_service.store_generated(
                                ts,
                                ps,
                                tenant_id=tenant_a.tenant_id,
                                category=FileCategory.EXPORT,
                                filename="expired_export.xlsx",
                                data=b"PK\x03\x04expired-export-content",
                                mime_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                                owner_account_id=sample.accounts["张明"].account_id,
                                owner_employee_id=sample.accounts["张明"].employee_ids_by_tenant["A"],
                                bound_object_type="export",
                                bound_object_id=str(exp_id),
                                purge_after=now - timedelta(hours=2),
                                storage_root=storage_root,
                            )
                            ts.add(
                                ExportJob(
                                    id=exp_id,
                                    source_key="users.employees",
                                    scope=ExportScope.ALL_FILTERED.value,
                                    status=ExportJobStatus.READY.value,
                                    initiator_account_id=sample.accounts["张明"].account_id,
                                    initiator_employee_id=sample.accounts["张明"].employee_ids_by_tenant["A"],
                                    normalized_query={},
                                    watermark_text="test",
                                    file_id=exp_file.id,
                                    file_name="expired_export.xlsx",
                                    row_count=1,
                                    finished_at=now - timedelta(hours=3),
                                    expires_at=now - timedelta(hours=2),
                                )
                            )
                            # 2) 超期 staged 文件
                            staged_file, _ = await files_service.store_generated(
                                ts,
                                ps,
                                tenant_id=tenant_a.tenant_id,
                                category=FileCategory.STAGED_UPLOAD,
                                filename="stale_staged.txt",
                                data=b"stale staged upload bytes",
                                mime_type="text/plain",
                                owner_account_id=sample.accounts["王芳"].account_id,
                                owner_employee_id=sample.accounts["王芳"].employee_ids_by_tenant["A"],
                                bound_object_type="tmp",
                                bound_object_id=str(uuid4()),
                                purge_after=None,
                                storage_root=storage_root,
                            )
                            staged_file.status = FileStatus.STAGED.value
                            staged_file.bound_object_type = None
                            staged_file.bound_object_id = None
                            staged_file.created_at = now - timedelta(days=10)

                            # 3) 到期 deleted 文件
                            deleted_file, _ = await files_service.store_generated(
                                ts,
                                ps,
                                tenant_id=tenant_a.tenant_id,
                                category=FileCategory.BUSINESS_ATTACHMENT,
                                filename="due_deleted.txt",
                                data=b"due deleted attachment bytes",
                                mime_type="text/plain",
                                owner_account_id=sample.accounts["王芳"].account_id,
                                owner_employee_id=sample.accounts["王芳"].employee_ids_by_tenant["A"],
                                bound_object_type="note",
                                bound_object_id=str(uuid4()),
                                purge_after=now - timedelta(hours=1),
                                storage_root=storage_root,
                            )
                            deleted_file.status = FileStatus.DELETED.value
                            deleted_file.bound_object_type = None
                            deleted_file.bound_object_id = None
                            deleted_file.deleted_at = now - timedelta(days=31)
                            await ts.flush()

                    # 4) 磁盘上的孤立文件（一个 48h 前，一个刚写入）
                    ns_dir = storage_root / StorageNamespace.tenant(tenant_a.tenant_id).prefix / "orphans"
                    ns_dir.mkdir(parents=True, exist_ok=True)
                    old_orphan = ns_dir / "old_orphan.bin"
                    old_orphan.write_bytes(b"old orphan")
                    old_mtime = (now - timedelta(hours=48)).timestamp()
                    os.utime(old_orphan, (old_mtime, old_mtime))

                    fresh_orphan = ns_dir / "fresh_orphan.bin"
                    fresh_orphan.write_bytes(b"fresh orphan")

                    return p_13, p_11, p_202502, exp_id, old_orphan, fresh_orphan
                finally:
                    await pool.dispose_all()
                    await eng.dispose()

            p_13, p_11, p_202502, exp_id, old_orphan, fresh_orphan = asyncio.run(_prepare_d3_and_e1())

            # 2) D3 平台审计分区：180d + 182 天未满自然 6 个月（2025-08-30）保留 -> 2025-09-01 满 6 个月删除；
            #    以及 365d 下 13m 被删、11m 保留，且每次删除均记录 audit.partition_dropped。
            async def _verify_platform_d3() -> None:
                eng = create_platform_engine(db_url)
                fac = create_platform_session_factory(eng)
                store = ConfigStore(platform_engine=eng, secret_box=SecretBox(enc_key), engine_pool=None)
                try:
                    # 临时将 retention.platform_audit_days 设为 180
                    async with fac() as ps, ps.begin():
                        ps.add(PlatformConfigValue(key=RETENTION_PLATFORM_AUDIT_DAYS_KEY, value_json=180))
                    await store.load_platform_snapshot()
                    with bind_config_store(store):
                        res_182 = await run_platform_audit_retention(
                            fac, now=datetime(2025, 8, 30, 0, 0, 0, tzinfo=SHANGHAI_TZ)
                        )
                        assert all(d.partition_name != p_202502 for d in res_182.dropped_partitions)
                        async with eng.connect() as c:
                            assert await _partition_exists(c, p_202502) is True

                        res_184 = await run_platform_audit_retention(
                            fac, now=datetime(2025, 9, 1, 0, 0, 0, tzinfo=SHANGHAI_TZ)
                        )
                        assert any(d.partition_name == p_202502 for d in res_184.dropped_partitions)
                        async with eng.connect() as c:
                            assert await _partition_exists(c, p_202502) is False

                    # 恢复为 365 天并在当前时钟执行：13m 删除，11m 保留
                    async with fac() as ps, ps.begin():
                        await ps.execute(
                            update(PlatformConfigValue)
                            .where(PlatformConfigValue.key == RETENTION_PLATFORM_AUDIT_DAYS_KEY)
                            .values(value_json=365)
                        )
                    await store.load_platform_snapshot()
                    with bind_config_store(store):
                        res_365 = await run_platform_audit_retention(fac, now=now)
                        assert any(d.partition_name == p_13 for d in res_365.dropped_partitions)
                        assert all(d.partition_name != p_11 for d in res_365.dropped_partitions)

                    async with eng.connect() as c:
                        assert await _partition_exists(c, p_13) is False
                        assert await _partition_exists(c, p_11) is True

                    async with fac() as ps:
                        dropped_logs = list(
                            (
                                await ps.execute(
                                    select(PlatformAuditLog).where(
                                        PlatformAuditLog.action == AuditAction.AUDIT_PARTITION_DROPPED.value
                                    )
                                )
                            )
                            .scalars()
                            .all()
                        )
                        dropped_names = {row.target_id for row in dropped_logs}
                        assert p_202502 in dropped_names
                        assert p_13 in dropped_names
                finally:
                    await eng.dispose()

            asyncio.run(_verify_platform_d3())

            # 3) 扇出（跳过维护中租户 B + 同日幂等去重）+ 真实 Procrastinate worker 消费 retention.tenant_sweep
            async def _verify_fanout_and_worker_e1() -> None:
                eng = create_platform_engine(db_url)
                fac = create_platform_session_factory(eng)
                store = ConfigStore(platform_engine=eng, secret_box=SecretBox(enc_key), engine_pool=None)
                try:
                    await store.load_platform_snapshot()
                    with bind_config_store(store):
                        r1 = await fanout_tenant_retention(fac, now=now)
                        assert r1.enqueued_count == 1
                        assert r1.skipped_tenants == 1
                        assert r1.deduplicated_count == 0

                        # 同日重复扇出 -> 同一业务操作编号去重
                        r2 = await fanout_tenant_retention(fac, now=now)
                        assert r2.enqueued_count == 0
                        assert r2.deduplicated_count == 1
                        assert r2.skipped_tenants == 1

                    # 核对 task_dispatches 中 visibility == system
                    async with fac() as ps:
                        td = (
                            await ps.execute(
                                select(TaskDispatch).where(TaskDispatch.task_name == "retention.tenant_sweep")
                            )
                        ).scalar_one()
                        assert td.visibility == "system"
                        assert td.tenant_id == tenant_a.tenant_id
                finally:
                    await eng.dispose()

            asyncio.run(_verify_fanout_and_worker_e1())

            # 真实 Procrastinate worker 消费队列中的 retention.tenant_sweep
            asyncio.run(drain_queued_tasks_once(db_url, file_storage_root=storage_root))

            # 4) 验证 D3（租户 ops 730d 保留 13m、access 365d 删除 13m）与 E1 清理结果
            async def _verify_tenant_d3_and_e1_results() -> None:
                eng = create_platform_engine(db_url)
                fac = create_platform_session_factory(eng)
                pool = TenantEnginePool()
                store = ConfigStore(platform_engine=eng, secret_box=SecretBox(enc_key), engine_pool=pool)
                try:
                    await store.load_platform_snapshot()
                    ops_13 = f"{TENANT_AUDIT_OPS_PARENT}_p{ym_13m[0]:04d}{ym_13m[1]:02d}"
                    acc_13 = f"{TENANT_AUDIT_ACCESS_PARENT}_p{ym_13m[0]:04d}{ym_13m[1]:02d}"
                    acc_11 = f"{TENANT_AUDIT_ACCESS_PARENT}_p{ym_11m[0]:04d}{ym_11m[1]:02d}"

                    async with (
                        fac() as ps,
                        open_tenant_session(tenant_a.tenant_id, platform_session=ps, engine_pool=pool) as ts,
                    ):
                        t_conn = await ts.connection()
                        # 租户 A 的 ops 设 730 天 -> 13m 保留；access 仍 365 天 -> 13m 删除、11m 保留
                        assert await _partition_exists(t_conn, ops_13) is True
                        assert await _partition_exists(t_conn, acc_13) is False
                        assert await _partition_exists(t_conn, acc_11) is True

                        # 三类文件全部 purged，用量归零
                        statuses = list((await ts.execute(select(StoredFile.status))).scalars().all())
                        assert len(statuses) == 3
                        assert all(st == FileStatus.PURGED.value for st in statuses)

                        usage = (
                            await ts.execute(select(TenantStorageUsage).where(TenantStorageUsage.id == 1))
                        ).scalar_one()
                        assert usage.used_bytes == 0
                        assert usage.file_count == 0

                        # 租户审计 retention.swept 已落盘
                        swept_rows = list(
                            (
                                await ts.execute(
                                    select(TenantAuditEvent).where(
                                        TenantAuditEvent.action == TenantAuditAction.RETENTION_SWEPT.value
                                    )
                                )
                            )
                            .scalars()
                            .all()
                        )
                        assert len(swept_rows) == 1
                        assert swept_rows[0].detail["expired_exports_purged"] == 1
                        assert swept_rows[0].detail["staged_files_purged"] == 1
                        assert swept_rows[0].detail["deleted_files_purged"] == 1
                        assert swept_rows[0].detail["orphan_files_deleted"] == 1

                    # 磁盘孤立文件：>24h 已删，刚写入保留
                    assert not old_orphan.exists()
                    assert fresh_orphan.exists()

                    # 重复执行单租户 sweep 幂等无副作用
                    with bind_config_store(store):
                        res_repeat = await run_tenant_retention_sweep(
                            fac,
                            tenant_id=tenant_a.tenant_id,
                            storage_root=storage_root,
                            engine_pool=pool,
                            now=now,
                        )
                        assert res_repeat.expired_exports_purged == 0
                        assert res_repeat.staged_files_purged == 0
                        assert res_repeat.deleted_files_purged == 0
                        assert res_repeat.orphan_files_deleted == 0
                        assert res_repeat.ops_dropped == ()
                        assert res_repeat.access_dropped == ()
                finally:
                    await pool.dispose_all()
                    await eng.dispose()

            asyncio.run(_verify_tenant_d3_and_e1_results())

            # 5) E1：到期导出文件被 purged 后，下载该导出仍返回 EXPORT_STALE (expired)
            app = create_app(settings=_build_settings(db_url, storage_root, enc_key=enc_key))
            with TestClient(app, base_url="https://testserver") as client:
                tok_zm = _login_tenant(
                    client,
                    username=sample.accounts["张明"].username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                r_dl = client.get(f"/api/v1/tenant/users/exports/{exp_id}/file", headers=_auth(tok_zm))
                assert r_dl.status_code == 409, r_dl.text
                assert r_dl.json()["code"] == ErrorCode.EXPORT_STALE.value
                assert r_dl.json()["detail"]["reason"] == "expired"

            # 6) 运维命令 `retention run --platform` & `--tenant <code>` 同步执行并写 retention.cli_run
            cli_settings = _build_settings(db_url, storage_root, enc_key=enc_key)
            out_plat = io.StringIO()
            err_plat = io.StringIO()
            rc_plat = cli_main(
                ["retention", "run", "--platform"],
                settings=cli_settings,
                stdout=out_plat,
                stderr=err_plat,
            )
            assert rc_plat == 0, err_plat.getvalue()
            assert "已完成平台审计留存清理" in out_plat.getvalue()

            out_ten = io.StringIO()
            err_ten = io.StringIO()
            rc_ten = cli_main(
                ["retention", "run", "--tenant", tenant_a.code],
                settings=cli_settings,
                stdout=out_ten,
                stderr=err_ten,
            )
            assert rc_ten == 0, err_ten.getvalue()
            assert f"已完成租户 {tenant_a.code} 留存清理" in out_ten.getvalue()

            async def _verify_cli_audit() -> None:
                eng = create_platform_engine(db_url)
                fac = create_platform_session_factory(eng)
                try:
                    async with fac() as ps:
                        cli_rows = list(
                            (
                                await ps.execute(
                                    select(PlatformAuditLog)
                                    .where(PlatformAuditLog.action == AuditAction.RETENTION_CLI_RUN.value)
                                    .order_by(PlatformAuditLog.occurred_at.asc())
                                )
                            )
                            .scalars()
                            .all()
                        )
                        assert len(cli_rows) == 2
                        scopes = {r.detail["target_scope"] for r in cli_rows}
                        assert scopes == {"platform", "tenant"}
                        for row in cli_rows:
                            assert row.actor_type is AuditActorType.CLI
                            os_user_val = row.detail["os_user"]
                            hostname_val = row.detail["hostname"]
                            assert isinstance(os_user_val, str)
                            assert os_user_val
                            assert isinstance(hostname_val, str)
                            assert hostname_val
                finally:
                    await eng.dispose()

            asyncio.run(_verify_cli_audit())
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))
