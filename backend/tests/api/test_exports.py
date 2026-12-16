"""正式导出与下载逐行对称复核集成测试（#56）。"""

import asyncio
import io
import json
import logging
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from pydantic import SecretStr
from sqlalchemy import delete, select, text

import app.modules.exports.service as exports_service
from app.auth import TenantAuditAction
from app.auth.field_policy import FIELD_EMPLOYEE_PHONE
from app.auth.permissions import (
    USER_EMPLOYEE_EDIT,
    USER_EMPLOYEE_EXPORT,
    USER_EMPLOYEE_READ,
)
from app.core.errors import ErrorCode
from app.core.secret_box import generate_encryption_key
from app.core.settings import AppEnv, Settings
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.platform.task_dispatches import TaskDispatch
from app.db.tenant.audit import TenantAuditEvent
from app.db.tenant.employees import Employee, EmployeeDepartment
from app.db.tenant.exports import ExportJob, ExportSnapshotRow
from app.db.tenant.outbox import TenantOutbox
from app.db.tenant.rbac import EmployeeRoleAssignment
from app.main import create_app
from app.modules.exports.schemas import ExportGeneratePayload
from app.tasks.app import import_task_modules
from app.tasks.outbox_relay import relay_all_ready_tenants_once, relay_tenant_outbox
from app.tasks.worker import drain_queued_tasks_once
from app.tenancy import TenantEnginePool, dispose_all_tenant_engines, open_tenant_session
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import (
    EXPECTED_EXPORT_ELIGIBLE,
    EXPECTED_LAYER1,
    GOLDEN_ACCOUNT_PASSWORD,
    build_golden_sample,
    cleanup_golden_sample,
)

_TARGET_RECORDS = frozenset({"R1", "R2", "R3", "R4"})


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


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


def _parse_xlsx(raw_bytes: bytes) -> tuple[str, str, str, list[str], list[list[str]]]:
    wb = load_workbook(io.BytesIO(raw_bytes), data_only=False)
    ws = wb.active
    assert ws is not None
    header_wm = str(ws.oddHeader.center.text or "")
    footer_wm = str(ws.oddFooter.center.text or "")
    row1_wm = str(ws.cell(row=1, column=1).value or "")
    # max_column 会遍历整个工作表。只读取一次列数，逐行校验不重复扫描所有单元格。
    width = ws.max_column
    col_headers = [str(ws.cell(row=2, column=c).value or "") for c in range(1, width + 1)]
    data_rows: list[list[str]] = []
    for row in ws.iter_rows(min_row=3, max_col=width, values_only=True):
        vals = ["" if value is None else str(value) for value in row]
        if any(vals):
            data_rows.append(vals)
    return header_wm, footer_wm, row1_wm, col_headers, data_rows


def test_golden_layer2_export_matrix_watermark_current_page_empty_and_hide_cell(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """#56 第一部分验收：黄金样表第二层矩阵、current_page 过滤、0 行 empty、水印快照与 hide 空单元格。"""
    storage_dir = tmp_path / "export_storage_l2"
    storage_dir.mkdir()

    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        settings = Settings(
            platform_database_url=SecretStr(p_url),
            token_signing_key=SecretStr(secrets.token_hex(32)),
            config_encryption_key=SecretStr(generate_encryption_key()),
            app_env=AppEnv.TEST,
            file_storage_root=storage_dir,
        )
        app = create_app(settings=settings)
        tenant_a = sample.tenants["A"]

        try:
            with TestClient(app, base_url="https://testserver") as client:
                # 1. 遍历 EXPECTED_EXPORT_ELIGIBLE 全部 6 组 (主体, 租户) 断言第二层导出资格与手机号脱敏一致性
                for (label, t_key), expected_r_nos in EXPECTED_EXPORT_ELIGIBLE.items():
                    t_sample = sample.tenants[t_key]
                    acc_sample = sample.accounts[label]
                    tok = _login_tenant(
                        client,
                        username=acc_sample.username,
                        password=GOLDEN_ACCOUNT_PASSWORD,
                        tenant_id=t_sample.tenant_id,
                    )
                    r_exp = client.post(
                        "/api/v1/tenant/users/exports",
                        headers=_auth(tok),
                        json={"scope": "all_filtered", "query": {"page": 1, "page_size": 50}},
                    )
                    if not expected_r_nos:
                        assert r_exp.status_code == 403, f"({label}, {t_key}) expected 403, got {r_exp.status_code}"
                        assert r_exp.json()["code"] == ErrorCode.PERMISSION_DENIED
                        continue

                    assert r_exp.status_code == 201, r_exp.text
                    job_json = r_exp.json()
                    assert job_json["status"] == "ready"
                    export_id = job_json["export_id"]

                    r_dl = client.get(f"/api/v1/tenant/users/exports/{export_id}/file", headers=_auth(tok))
                    assert r_dl.status_code == 200, r_dl.text
                    assert "filename*=UTF-8''" in r_dl.headers["content-disposition"]

                    header_wm, footer_wm, row1_wm, headers, rows = _parse_xlsx(r_dl.content)
                    assert headers == [
                        "工号",
                        "姓名",
                        "登录账号",
                        "邮箱",
                        "手机号",
                        "主部门",
                        "兼职部门",
                        "岗位",
                        "角色",
                        "成员状态",
                        "最后登录时间",
                    ]
                    for wm in (header_wm, footer_wm, row1_wm):
                        assert f"导出人：{label}（{acc_sample.username}）" in wm
                        assert f"租户：{t_sample.name}" in wm
                        assert "导出时间：" in wm

                    exported_r_map = {row[0]: row[4] for row in rows if row[0] in _TARGET_RECORDS}
                    assert set(exported_r_map) == set(expected_r_nos)
                    for r_no, cell_phone in exported_r_map.items():
                        exp_phone = EXPECTED_LAYER1[(label, t_key)][r_no].phone or ""
                        assert cell_phone == exp_phone

                # 2. 张明 current_page：列表同页可见 R2（脱敏），但 current_page 导出自动剔除无导出权的 R2
                zm = sample.accounts["张明"]
                tok_zm = _login_tenant(
                    client,
                    username=zm.username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                r_cp = client.post(
                    "/api/v1/tenant/users/exports",
                    headers=_auth(tok_zm),
                    json={"scope": "current_page", "query": {"page": 1, "page_size": 50}},
                )
                assert r_cp.status_code == 201, r_cp.text
                cp_dl = client.get(
                    f"/api/v1/tenant/users/exports/{r_cp.json()['export_id']}/file",
                    headers=_auth(tok_zm),
                )
                assert cp_dl.status_code == 200
                _h, _f, _r1, _cols, cp_rows = _parse_xlsx(cp_dl.content)
                cp_r_nos = {row[0] for row in cp_rows if row[0] in _TARGET_RECORDS}
                assert cp_r_nos == {"R1"}

                # 核对数据库快照行的部门域与字段策略级别和文件逐行一致
                cp_export_id = UUID(r_cp.json()["export_id"])

                async def _check_snapshot_rows() -> None:
                    pool = TenantEnginePool()
                    eng = create_platform_engine(p_url)
                    fac = create_platform_session_factory(eng)
                    try:
                        async with (
                            fac() as p_s,
                            open_tenant_session(tenant_a.tenant_id, platform_session=p_s, engine_pool=pool) as t_s,
                        ):
                            snaps = list(
                                (
                                    await t_s.execute(
                                        select(ExportSnapshotRow)
                                        .where(ExportSnapshotRow.export_job_id == cp_export_id)
                                        .order_by(ExportSnapshotRow.row_index.asc())
                                    )
                                )
                                .scalars()
                                .all()
                            )
                            assert len(snaps) == len(cp_rows)
                            r1_snap = next(s for s in snaps if s.object_id == tenant_a.records["R1"])
                            assert r1_snap.domain_id == tenant_a.departments["sales_1"]
                            assert r1_snap.field_levels == {FIELD_EMPLOYEE_PHONE: "plain"}
                    finally:
                        await pool.dispose_all()
                        await eng.dispose()

                asyncio.run(_check_snapshot_rows())

                # 3. 有导出资格但筛选 0 行 -> 201 empty，不生成文件，下载返 409 EXPORT_NOT_READY (status=empty)
                r_empty = client.post(
                    "/api/v1/tenant/users/exports",
                    headers=_auth(tok_zm),
                    json={
                        "scope": "all_filtered",
                        "query": {"page": 1, "page_size": 20, "keyword": "NO_SUCH_EMP_999"},
                    },
                )
                assert r_empty.status_code == 201, r_empty.text
                assert r_empty.json()["status"] == "empty"
                assert r_empty.json()["row_count"] == 0
                assert r_empty.json()["file_name"] is None
                empty_id = r_empty.json()["export_id"]

                r_dl_empty = client.get(f"/api/v1/tenant/users/exports/{empty_id}/file", headers=_auth(tok_zm))
                assert r_dl_empty.status_code == 409
                assert r_dl_empty.json()["code"] == ErrorCode.EXPORT_NOT_READY
                assert r_dl_empty.json()["detail"] == {"status": "empty"}

                # 4. 有导出码但与读权限在不同部门域（无交集）-> 服务层拦下返 403 PERMISSION_DENIED；
                #    以及手机号策略为 hide 时导出单元格为空字符串
                tok_admin = _login_tenant(
                    client,
                    username=tenant_a.initial_admin_username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                r_export_only_role = client.post(
                    "/api/v1/tenant/roles",
                    headers=_auth(tok_admin),
                    json={
                        "code": "export_only_role",
                        "name": "仅导出无读权角色",
                        "permission_codes": [USER_EMPLOYEE_EXPORT],
                        "data_scope": {"type": "department", "department_ids": []},
                        "field_policies": [],
                    },
                )
                assert r_export_only_role.status_code == 201
                export_only_role_id = r_export_only_role.json()["role_id"]

                # 赵磊原本在 sales_2 持 staff（仅读），在 finance 给他分配 export_only_role（仅导出）-> 读写域无交集
                zl = sample.accounts["赵磊"]
                r_disjoint_assign = client.post(
                    "/api/v1/tenant/roles/assignments",
                    headers=_auth(tok_admin),
                    json={
                        "employee_id": str(zl.employee_ids_by_tenant["A"]),
                        "role_id": export_only_role_id,
                        "department_id": str(tenant_a.departments["finance"]),
                    },
                )
                assert r_disjoint_assign.status_code == 201
                tok_zl = _login_tenant(
                    client,
                    username=zl.username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                r_zl_disjoint = client.post(
                    "/api/v1/tenant/users/exports",
                    headers=_auth(tok_zl),
                    json={"scope": "all_filtered", "query": {}},
                )
                assert r_zl_disjoint.status_code == 403
                assert r_zl_disjoint.json()["code"] == ErrorCode.PERMISSION_DENIED

                # 再在 sales_2 给赵磊建一个 hide + 读 + 导出的角色，验证导出单元格手机号为空字符串 ""
                r_hide_export_role = client.post(
                    "/api/v1/tenant/roles",
                    headers=_auth(tok_admin),
                    json={
                        "code": "hide_exporter",
                        "name": "隐藏手机号导出角色",
                        "permission_codes": [USER_EMPLOYEE_READ, USER_EMPLOYEE_EXPORT],
                        "data_scope": {"type": "department", "department_ids": []},
                        "field_policies": [{"field_key": FIELD_EMPLOYEE_PHONE, "level": "hide"}],
                    },
                )
                assert r_hide_export_role.status_code == 201
                # 先移除赵磊在 sales_2 的 staff（避免 mask 宽于 hide）并赋 hide_exporter
                r_zl_det = client.get(
                    f"/api/v1/tenant/users/employees/{zl.employee_ids_by_tenant['A']}",
                    headers=_auth(tok_admin),
                )
                zl_staff_assign_id = next(
                    a["assignment_id"]
                    for a in r_zl_det.json()["role_assignments"]
                    if a["role"]["role_id"] == str(tenant_a.roles["staff"])
                )
                assert (
                    client.delete(
                        f"/api/v1/tenant/roles/assignments/{zl_staff_assign_id}", headers=_auth(tok_admin)
                    ).status_code
                    == 204
                )
                assert (
                    client.post(
                        "/api/v1/tenant/roles/assignments",
                        headers=_auth(tok_admin),
                        json={
                            "employee_id": str(zl.employee_ids_by_tenant["A"]),
                            "role_id": r_hide_export_role.json()["role_id"],
                            "department_id": str(tenant_a.departments["sales_2"]),
                        },
                    ).status_code
                    == 201
                )
                r_zl_hide_exp = client.post(
                    "/api/v1/tenant/users/exports",
                    headers=_auth(tok_zl),
                    json={"scope": "all_filtered", "query": {"keyword": "R2"}},
                )
                assert r_zl_hide_exp.status_code == 201
                r_zl_dl = client.get(
                    f"/api/v1/tenant/users/exports/{r_zl_hide_exp.json()['export_id']}/file",
                    headers=_auth(tok_zl),
                )
                assert r_zl_dl.status_code == 200
                _h, _f, _r1, _cols, hide_rows = _parse_xlsx(r_zl_dl.content)
                assert len(hide_rows) == 1
                assert hide_rows[0][0] == "R2"
                assert hide_rows[0][4] == ""
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_export_sync_async_thresholds_outbox_worker_permission_loss_and_idempotency(
    platform_admin_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#56 异步验收：sync=2 / async=4 分界、发件箱+worker 生成、执行前失权 failed 与重复投递幂等。"""
    storage_dir = tmp_path / "export_storage_async"
    storage_dir.mkdir()

    monkeypatch.setattr(exports_service, "get_export_sync_max_rows", lambda: 2)
    monkeypatch.setattr(exports_service, "get_export_async_max_rows", lambda: 4)

    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        settings = Settings(
            platform_database_url=SecretStr(p_url),
            token_signing_key=SecretStr(secrets.token_hex(32)),
            config_encryption_key=SecretStr(generate_encryption_key()),
            app_env=AppEnv.TEST,
            file_storage_root=storage_dir,
        )
        app = create_app(settings=settings)
        tenant_a = sample.tenants["A"]
        zm = sample.accounts["张明"]

        try:
            with TestClient(app, base_url="https://testserver") as client:
                tok_admin = _login_tenant(
                    client,
                    username=tenant_a.initial_admin_username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                tok_zm = _login_tenant(
                    client,
                    username=zm.username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )

                # 张明在 sales_1 共有 4 名员工（R1、张明、李华、陈静）；管理员全租户共有 9 名正式成员员工
                # 1) 管理员导出全部 9 行 (> async_max=4) -> 422 EXPORT_ROW_LIMIT_EXCEEDED
                r_over = client.post(
                    "/api/v1/tenant/users/exports",
                    headers=_auth(tok_admin),
                    json={"scope": "all_filtered", "query": {}},
                )
                assert r_over.status_code == 422, r_over.text
                assert r_over.json()["code"] == ErrorCode.EXPORT_ROW_LIMIT_EXCEEDED
                assert r_over.json()["detail"] == {"row_count": 9, "limit": 4}

                # 2) 管理员按 sales_2 筛选（R2 + 赵磊 = 2 行，<= sync_max=2）-> 201 ready
                r_sync_2 = client.post(
                    "/api/v1/tenant/users/exports",
                    headers=_auth(tok_admin),
                    json={
                        "scope": "all_filtered",
                        "query": {
                            "department_id": str(tenant_a.departments["sales_2"]),
                            "include_descendants": False,
                        },
                    },
                )
                assert r_sync_2.status_code == 201, r_sync_2.text
                assert r_sync_2.json()["status"] == "ready"
                assert r_sync_2.json()["row_count"] == 2

                # 3) 张明按 keyword="SUBJ_" 筛选 sales_1（SUBJ_ZM、SUBJ_LH、SUBJ_CJ = 3 行，2 < 3 <= 4）-> 202 queued
                r_async_3 = client.post(
                    "/api/v1/tenant/users/exports",
                    headers=_auth(tok_zm),
                    json={"scope": "all_filtered", "query": {"keyword": "SUBJ_"}},
                )
                assert r_async_3.status_code == 202, r_async_3.text
                async_job_id = UUID(r_async_3.json()["export_id"])
                assert r_async_3.json()["status"] == "queued"
                assert r_async_3.json()["row_count"] == 3

                # queued 状态下下载 -> 409 EXPORT_NOT_READY (status=queued)
                r_dl_queued = client.get(
                    f"/api/v1/tenant/users/exports/{async_job_id}/file",
                    headers=_auth(tok_zm),
                )
                assert r_dl_queued.status_code == 409
                assert r_dl_queued.json()["code"] == ErrorCode.EXPORT_NOT_READY
                assert r_dl_queued.json()["detail"] == {"status": "queued"}

                # 经真实发件箱转交 + Procrastinate worker 消费 -> ready，且重复执行同一任务不重复生成
                async def _relay_and_run_worker_and_verify_idempotent() -> None:
                    pool = TenantEnginePool()
                    eng = create_platform_engine(p_url)
                    fac = create_platform_session_factory(eng)
                    try:
                        async with (
                            fac() as p_s,
                            open_tenant_session(tenant_a.tenant_id, platform_session=p_s, engine_pool=pool) as t_s,
                        ):
                            outbox_rows = list((await t_s.execute(select(TenantOutbox))).scalars().all())
                            assert len(outbox_rows) == 1

                        import_task_modules()
                        relay_res = await relay_tenant_outbox(tenant_a.tenant_id, fac, engine_pool=pool)
                        assert relay_res.relayed_count == 1
                        await drain_queued_tasks_once(p_url, file_storage_root=storage_dir)

                        # 重复执行同一导出载荷：因已为 ready，直接返回 False，文件哈希不变
                        second_run = await exports_service.execute_export_generate_task(
                            platform_session_factory=fac,
                            payload=ExportGeneratePayload(
                                payload_version=1,
                                tenant_id=tenant_a.tenant_id,
                                export_id=async_job_id,
                            ),
                            storage_root=storage_dir,
                            engine_pool=pool,
                        )
                        assert second_run is False
                    finally:
                        await pool.dispose_all()
                        await eng.dispose()

                asyncio.run(_relay_and_run_worker_and_verify_idempotent())

                r_polled = client.get(f"/api/v1/tenant/users/exports/{async_job_id}", headers=_auth(tok_zm))
                assert r_polled.status_code == 200
                assert r_polled.json()["status"] == "ready"
                assert r_polled.json()["row_count"] == 3

                r_dl_ready = client.get(
                    f"/api/v1/tenant/users/exports/{async_job_id}/file",
                    headers=_auth(tok_zm),
                )
                assert r_dl_ready.status_code == 200
                _h, _f, _r1, _cols, async_rows = _parse_xlsx(r_dl_ready.content)
                assert len(async_rows) == 3

                # 4) 异步执行前收回发起人全部导出权限 -> worker 执行后标记 failed（"导出权限已变化"）
                r_async_revoked = client.post(
                    "/api/v1/tenant/users/exports",
                    headers=_auth(tok_zm),
                    json={"scope": "all_filtered", "query": {"keyword": "SUBJ_"}},
                )
                assert r_async_revoked.status_code == 202
                revoked_job_id = r_async_revoked.json()["export_id"]

                r_zm_det = client.get(
                    f"/api/v1/tenant/users/employees/{zm.employee_ids_by_tenant['A']}",
                    headers=_auth(tok_admin),
                )
                zm_mgr_assign_id = next(
                    a["assignment_id"]
                    for a in r_zm_det.json()["role_assignments"]
                    if a["role"]["role_id"] == str(tenant_a.roles["dept_manager"])
                )
                assert (
                    client.delete(
                        f"/api/v1/tenant/roles/assignments/{zm_mgr_assign_id}", headers=_auth(tok_admin)
                    ).status_code
                    == 204
                )

                async def _relay_and_run_for_revoked() -> tuple[str, str | None]:
                    pool = TenantEnginePool()
                    eng = create_platform_engine(p_url)
                    fac = create_platform_session_factory(eng)
                    try:
                        await relay_tenant_outbox(tenant_a.tenant_id, fac, engine_pool=pool)
                        await drain_queued_tasks_once(p_url, file_storage_root=storage_dir)
                        async with (
                            fac() as p_s,
                            open_tenant_session(tenant_a.tenant_id, platform_session=p_s, engine_pool=pool) as t_s,
                        ):
                            job = await t_s.get(ExportJob, UUID(revoked_job_id))
                            assert job is not None
                            return job.status, job.error_message
                    finally:
                        await pool.dispose_all()
                        await eng.dispose()

                st, err_msg = asyncio.run(_relay_and_run_for_revoked())
                assert st == "failed"
                assert err_msg == "导出权限已变化"
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


@pytest.mark.parametrize("fault", ["before_commit", "after_commit", "heartbeat", "terminal"])
def test_export_worker_recovery(
    platform_admin_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    """提交后写回失败须保留原文件；失联或终态作业须可手动重试，活跃作业不得误回收。"""
    monkeypatch.setattr(exports_service, "get_export_sync_max_rows", lambda: 0)
    with temporary_platform_database(platform_admin_url) as (_, url):
        sample = asyncio.run(build_golden_sample(url))
        tenant_id = sample.tenants["A"].tenant_id
        settings = Settings(
            platform_database_url=SecretStr(url),
            token_signing_key=SecretStr(secrets.token_hex(32)),
            config_encryption_key=SecretStr(generate_encryption_key()),
            app_env=AppEnv.TEST,
            file_storage_root=tmp_path,
        )
        try:
            with TestClient(create_app(settings=settings), base_url="https://testserver") as client:
                token = _login_tenant(
                    client,
                    username=sample.accounts["张明"].username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_id,
                )
                resp = client.post(
                    "/api/v1/tenant/users/exports", headers=_auth(token), json={"scope": "all_filtered", "query": {}}
                )
                assert resp.status_code == 202, resp.text
                export_id = UUID(resp.json()["export_id"])
                path = f"/api/v1/tenant/users/exports/{export_id}"

                async def _exercise() -> None:
                    engine = create_platform_engine(url)
                    factory = create_platform_session_factory(engine)
                    pool = TenantEnginePool()
                    try:
                        import_task_modules()
                        await relay_tenant_outbox(tenant_id, factory, engine_pool=pool)
                        dispatch_query = select(TaskDispatch).where(
                            TaskDispatch.tenant_id == tenant_id, TaskDispatch.subject_id == str(export_id)
                        )
                        if fault in ("before_commit", "after_commit"):
                            before = fault == "before_commit"
                            function = "write_tenant_audit" if before else "mark_succeeded"
                            with monkeypatch.context() as patch:
                                disconnect = AsyncMock(side_effect=ConnectionError("模拟导出写回断连"))
                                patch.setattr(exports_service, function, disconnect)
                                await drain_queued_tasks_once(url, file_storage_root=tmp_path)
                                disconnect.assert_awaited()
                            assert len([f for f in tmp_path.rglob("*") if f.is_file()]) == (0 if before else 1)
                        else:
                            async with (
                                factory() as ps,
                                open_tenant_session(tenant_id, platform_session=ps, engine_pool=pool) as ts,
                            ):
                                job = await ts.get(ExportJob, export_id)
                                assert job is not None
                                job.status = "running"
                                await ts.commit()
                                dispatch = (await ps.execute(dispatch_query)).scalar_one()
                                dispatch.status = "running"
                                worker_id = await ps.scalar(text("SELECT procrastinate_register_worker_v1()"))
                                job_id = dispatch.procrastinate_job_id
                                await ps.execute(
                                    text("UPDATE procrastinate_jobs SET status='doing', worker_id=:w WHERE id=:j"),
                                    {"w": worker_id, "j": job_id},
                                )
                                await ps.commit()
                            await relay_all_ready_tenants_once(factory, engine_pool=pool)
                            async with factory() as ps, ps.begin():
                                assert (await ps.execute(dispatch_query)).scalar_one().status == "running"
                                if fault == "heartbeat":
                                    # 先模拟 150 秒心跳抖动（超过 120 秒并发统计阈值但低于 300 秒保守清理阈值）
                                    await ps.execute(
                                        text(
                                            "UPDATE procrastinate_workers SET last_heartbeat="
                                            "now()-interval '150 seconds' WHERE id=:w"
                                        ),
                                        {"w": worker_id},
                                    )
                                else:
                                    await ps.execute(
                                        text("SELECT procrastinate_finish_job_v1(:j, 'failed', false)"), {"j": job_id}
                                    )
                        if fault == "heartbeat":
                            # 低于 300s 保守阈值的瞬时抖动不得清理 worker，也不得抢先结束 doing 作业（#267 第 2 项）。
                            await relay_all_ready_tenants_once(factory, engine_pool=pool)
                            async with factory() as ps:
                                assert (await ps.execute(dispatch_query)).scalar_one().status == "running"
                                assert (
                                    await ps.scalar(
                                        text("SELECT status FROM procrastinate_jobs WHERE id=:j"),
                                        {"j": job_id},
                                    )
                                    == "doing"
                                )
                            # 超过 300 秒保守阈值后，转交轮次自动周期清理失联 worker；持行锁期间仍跳过，释锁后再回收。
                            async with factory() as ps, ps.begin():
                                await ps.execute(
                                    text(
                                        "UPDATE procrastinate_workers SET last_heartbeat="
                                        "now()-interval '10 minutes' WHERE id=:w"
                                    ),
                                    {"w": worker_id},
                                )
                            async with (
                                factory() as ps,
                                open_tenant_session(tenant_id, platform_session=ps, engine_pool=pool) as ts,
                            ):
                                await ts.get(ExportJob, export_id, with_for_update=True)
                                await asyncio.wait_for(relay_all_ready_tenants_once(factory, engine_pool=pool), 5)
                                assert (await ps.execute(dispatch_query)).scalar_one().status == "running"
                                assert (
                                    await ps.scalar(
                                        text("SELECT worker_id FROM procrastinate_jobs WHERE id=:j"),
                                        {"j": job_id},
                                    )
                                    is None
                                )
                        await relay_all_ready_tenants_once(factory, engine_pool=pool)
                        async with factory() as ps:
                            dispatch = (await ps.execute(dispatch_query)).scalar_one()
                            if fault == "after_commit":
                                assert dispatch.status == "succeeded"
                                assert dispatch.progress_done == dispatch.progress_total == 4
                                assert dispatch.stage_label == "导出已完成"
                            else:
                                assert dispatch.status == "failed"
                                assert dispatch.retryable
                                assert (
                                    await ps.scalar(
                                        text("SELECT status FROM procrastinate_jobs WHERE id=:j"),
                                        {"j": dispatch.procrastinate_job_id},
                                    )
                                    == "failed"
                                )
                    finally:
                        await pool.dispose_all()
                        await engine.dispose()

                asyncio.run(_exercise())
                if fault != "after_commit":
                    assert client.get(path, headers=_auth(token)).json()["status"] == "failed"
                    retry = client.post(f"{path}/retry", headers=_auth(token))
                    assert retry.status_code == 202, retry.text

                    async def _retry() -> None:
                        engine = create_platform_engine(url)
                        pool = TenantEnginePool()
                        try:
                            await relay_tenant_outbox(
                                tenant_id, create_platform_session_factory(engine), engine_pool=pool
                            )
                            await drain_queued_tasks_once(url, file_storage_root=tmp_path)
                        finally:
                            await pool.dispose_all()
                            await engine.dispose()

                    asyncio.run(_retry())
                download = client.get(f"{path}/file", headers=_auth(token))
                assert download.status_code == 200
                assert len(_parse_xlsx(download.content)[-1]) == 4
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_download_per_row_symmetric_reverification_tamper_isolation_and_audit_safety(
    platform_admin_url: str,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """#56 第二部分验收：同部门混合导出收窄为 self 拒下、放宽放行、降级/撤权/调岗/删行/过期/隔离/篡改与审计脱敏。"""
    storage_dir = tmp_path / "export_storage_verify"
    storage_dir.mkdir()

    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        settings = Settings(
            platform_database_url=SecretStr(p_url),
            token_signing_key=SecretStr(secrets.token_hex(32)),
            config_encryption_key=SecretStr(generate_encryption_key()),
            app_env=AppEnv.TEST,
            file_storage_root=storage_dir,
        )
        app = create_app(settings=settings)
        tenant_a = sample.tenants["A"]
        tenant_b = sample.tenants["B"]
        zm = sample.accounts["张明"]
        wf = sample.accounts["王芳"]

        try:
            with caplog.at_level(logging.INFO), TestClient(app, base_url="https://testserver") as client:
                tok_admin_a = _login_tenant(
                    client,
                    username=tenant_a.initial_admin_username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                tok_admin_b = _login_tenant(
                    client,
                    username=tenant_b.initial_admin_username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_b.tenant_id,
                )
                tok_zm = _login_tenant(
                    client,
                    username=zm.username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                tok_wf = _login_tenant(
                    client,
                    username=wf.username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )

                dept_mgr_id = str(tenant_a.roles["dept_manager"])

                def _update_dept_mgr(*, scope_type: str, phone_level: str) -> None:
                    cur = client.get(f"/api/v1/tenant/roles/{dept_mgr_id}", headers=_auth(tok_admin_a)).json()
                    res = client.put(
                        f"/api/v1/tenant/roles/{dept_mgr_id}",
                        headers=_auth(tok_admin_a),
                        json={
                            "name": "部门经理",
                            "permission_codes": [USER_EMPLOYEE_READ, USER_EMPLOYEE_EDIT, USER_EMPLOYEE_EXPORT],
                            "data_scope": {"type": scope_type, "department_ids": []},
                            "field_policies": [{"field_key": FIELD_EMPLOYEE_PHONE, "level": phone_level}],
                            "version": cur["version"],
                        },
                    )
                    assert res.status_code == 200, res.text

                # 1.【硬验收】同一部门两人混合导出后，范围从 department 收窄为 self -> 下载旧文件返 EXPORT_STALE
                _update_dept_mgr(scope_type="department", phone_level="mask")
                r_mixed = client.post(
                    "/api/v1/tenant/users/exports",
                    headers=_auth(tok_zm),
                    json={
                        "scope": "all_filtered",
                        "query": {
                            "department_id": str(tenant_a.departments["sales_1"]),
                            "include_descendants": False,
                        },
                    },
                )
                assert r_mixed.status_code == 201, r_mixed.text
                mixed_id = r_mixed.json()["export_id"]
                assert (
                    client.get(f"/api/v1/tenant/users/exports/{mixed_id}/file", headers=_auth(tok_zm)).status_code
                    == 200
                )

                # 2. 权限放宽（手机号从 mask 放宽为 plain）不影响旧 mask 导出文件下载
                _update_dept_mgr(scope_type="department", phone_level="plain")
                assert (
                    client.get(f"/api/v1/tenant/users/exports/{mixed_id}/file", headers=_auth(tok_zm)).status_code
                    == 200
                )

                # 收窄数据范围：department -> self -> 旧混合文件因含非本人记录 R1 被拒
                _update_dept_mgr(scope_type="self", phone_level="plain")
                r_narrowed = client.get(f"/api/v1/tenant/users/exports/{mixed_id}/file", headers=_auth(tok_zm))
                assert r_narrowed.status_code == 409
                assert r_narrowed.json()["code"] == ErrorCode.EXPORT_STALE
                assert r_narrowed.json()["detail"] == {"reason": "authorization_changed"}

                # 恢复为 department_and_below + plain，让张明专门导出 R1（1 行明文）验证其余对称拒绝分支
                _update_dept_mgr(scope_type="department_and_below", phone_level="plain")
                r_r1_exp = client.post(
                    "/api/v1/tenant/users/exports",
                    headers=_auth(tok_zm),
                    json={"scope": "all_filtered", "query": {"keyword": "R1"}},
                )
                assert r_r1_exp.status_code == 201
                r1_export_id = r_r1_exp.json()["export_id"]
                assert (
                    client.get(f"/api/v1/tenant/users/exports/{r1_export_id}/file", headers=_auth(tok_zm)).status_code
                    == 200
                )

                # 3. 他人（王芳）查询/下载张明发起的导出 & 其他租户（租户 B 管理员）访问 -> 404 NOT_FOUND
                assert (
                    client.get(f"/api/v1/tenant/users/exports/{r1_export_id}", headers=_auth(tok_wf)).status_code == 404
                )
                assert (
                    client.get(f"/api/v1/tenant/users/exports/{r1_export_id}/file", headers=_auth(tok_wf)).status_code
                    == 404
                )
                assert (
                    client.get(
                        f"/api/v1/tenant/users/exports/{r1_export_id}/file", headers=_auth(tok_admin_b)
                    ).status_code
                    == 404
                )

                # 4. 手机号策略从 plain 降为 mask -> 下载旧明文文件返 EXPORT_STALE(authorization_changed)
                _update_dept_mgr(scope_type="department_and_below", phone_level="mask")
                r_deg = client.get(f"/api/v1/tenant/users/exports/{r1_export_id}/file", headers=_auth(tok_zm))
                assert r_deg.status_code == 409
                assert r_deg.json()["code"] == ErrorCode.EXPORT_STALE
                assert r_deg.json()["detail"] == {"reason": "authorization_changed"}
                _update_dept_mgr(scope_type="department_and_below", phone_level="plain")

                # 5. R1 被调岗到张明无导出权的 finance 部门 -> EXPORT_STALE(authorization_changed)
                r1_id = tenant_a.records["R1"]
                r1_det = client.get(f"/api/v1/tenant/users/employees/{r1_id}", headers=_auth(tok_admin_a)).json()
                r_tr = client.post(
                    f"/api/v1/tenant/users/employees/{r1_id}/transfer",
                    headers=_auth(tok_admin_a),
                    json={
                        "to_department_id": str(tenant_a.departments["finance"]),
                        "revoke_old_roles": False,
                        "version": r1_det["version"],
                    },
                )
                assert r_tr.status_code == 200, r_tr.text

                r_moved = client.get(f"/api/v1/tenant/users/exports/{r1_export_id}/file", headers=_auth(tok_zm))
                assert r_moved.status_code == 409
                assert r_moved.json()["code"] == ErrorCode.EXPORT_STALE
                assert r_moved.json()["detail"] == {"reason": "authorization_changed"}

                # 调回 sales_1 恢复下载
                r_tr_back = client.post(
                    f"/api/v1/tenant/users/employees/{r1_id}/transfer",
                    headers=_auth(tok_admin_a),
                    json={
                        "to_department_id": str(tenant_a.departments["sales_1"]),
                        "revoke_old_roles": False,
                        "version": r_tr.json()["version"],
                    },
                )
                assert r_tr_back.status_code == 200

                # 6. sales_1 导出权被收回（sales_2 仍保导出权以通过路由第 10 步）-> authorization_changed；
                #    再彻底收回全部导出权 -> 路由级直接 403 PERMISSION_DENIED
                r_assign_s2 = client.post(
                    "/api/v1/tenant/roles/assignments",
                    headers=_auth(tok_admin_a),
                    json={
                        "employee_id": str(zm.employee_ids_by_tenant["A"]),
                        "role_id": dept_mgr_id,
                        "department_id": str(tenant_a.departments["sales_2"]),
                    },
                )
                assert r_assign_s2.status_code == 201
                s2_assign_id = r_assign_s2.json()["assignment_id"]

                zm_det = client.get(
                    f"/api/v1/tenant/users/employees/{zm.employee_ids_by_tenant['A']}",
                    headers=_auth(tok_admin_a),
                ).json()
                s1_assign_id = next(
                    a["assignment_id"]
                    for a in zm_det["role_assignments"]
                    if a["department"]["department_id"] == str(tenant_a.departments["sales_1"])
                    and a["role"]["role_id"] == dept_mgr_id
                )
                assert (
                    client.delete(
                        f"/api/v1/tenant/roles/assignments/{s1_assign_id}", headers=_auth(tok_admin_a)
                    ).status_code
                    == 204
                )
                r_s1_revoked = client.get(f"/api/v1/tenant/users/exports/{r1_export_id}/file", headers=_auth(tok_zm))
                assert r_s1_revoked.status_code == 409
                assert r_s1_revoked.json()["code"] == ErrorCode.EXPORT_STALE
                assert r_s1_revoked.json()["detail"] == {"reason": "authorization_changed"}

                # 连 sales_2 的 dept_manager 一并撤销 -> 完全失去 user:employee:export，路由级即 403 PERMISSION_DENIED
                assert (
                    client.delete(
                        f"/api/v1/tenant/roles/assignments/{s2_assign_id}", headers=_auth(tok_admin_a)
                    ).status_code
                    == 204
                )
                r_no_perm = client.get(f"/api/v1/tenant/users/exports/{r1_export_id}/file", headers=_auth(tok_zm))
                assert r_no_perm.status_code == 403
                assert r_no_perm.json()["code"] == ErrorCode.PERMISSION_DENIED

                # 恢复张明在 sales_1 的 dept_manager
                assert (
                    client.post(
                        "/api/v1/tenant/roles/assignments",
                        headers=_auth(tok_admin_a),
                        json={
                            "employee_id": str(zm.employee_ids_by_tenant["A"]),
                            "role_id": dept_mgr_id,
                            "department_id": str(tenant_a.departments["sales_1"]),
                        },
                    ).status_code
                    == 201
                )

                # 7. 文件到期 -> EXPORT_STALE(expired)
                async def _set_job_expired(flag: bool) -> None:
                    pool = TenantEnginePool()
                    eng = create_platform_engine(p_url)
                    fac = create_platform_session_factory(eng)
                    try:
                        async with (
                            fac() as p_s,
                            open_tenant_session(tenant_a.tenant_id, platform_session=p_s, engine_pool=pool) as t_s,
                        ):
                            job = await t_s.get(ExportJob, UUID(r1_export_id))
                            assert job is not None
                            job.expires_at = (
                                datetime.now(UTC) - timedelta(seconds=10)
                                if flag
                                else datetime.now(UTC) + timedelta(days=7)
                            )
                            await t_s.commit()
                    finally:
                        await pool.dispose_all()
                        await eng.dispose()

                asyncio.run(_set_job_expired(True))
                r_exp_stale = client.get(f"/api/v1/tenant/users/exports/{r1_export_id}/file", headers=_auth(tok_zm))
                assert r_exp_stale.status_code == 409
                assert r_exp_stale.json()["code"] == ErrorCode.EXPORT_STALE
                assert r_exp_stale.json()["detail"] == {"reason": "expired"}
                asyncio.run(_set_job_expired(False))

                # 8. 文件在磁盘上被篡改 -> 500 INTERNAL_ERROR，且日志含 file_id/export_id、绝不含文件路径
                async def _resolve_r1_stored_file_path() -> Path:
                    from app.db.tenant.files import StoredFile

                    pool = TenantEnginePool()
                    eng = create_platform_engine(p_url)
                    fac = create_platform_session_factory(eng)
                    try:
                        async with (
                            fac() as p_s,
                            open_tenant_session(tenant_a.tenant_id, platform_session=p_s, engine_pool=pool) as t_s,
                        ):
                            row = (
                                await t_s.execute(
                                    select(StoredFile.storage_key)
                                    .join(ExportJob, ExportJob.file_id == StoredFile.id)
                                    .where(ExportJob.id == UUID(r1_export_id))
                                )
                            ).scalar_one()
                            return storage_dir / str(row)
                    finally:
                        await pool.dispose_all()
                        await eng.dispose()

                stored_xlsx = asyncio.run(_resolve_r1_stored_file_path())
                assert stored_xlsx.is_file()
                orig_bytes = stored_xlsx.read_bytes()
                stored_xlsx.write_bytes(orig_bytes + b"TAMPER")

                r_tampered = client.get(f"/api/v1/tenant/users/exports/{r1_export_id}/file", headers=_auth(tok_zm))
                assert r_tampered.status_code == 500
                assert r_tampered.json()["code"] == ErrorCode.INTERNAL_ERROR
                stored_xlsx.write_bytes(orig_bytes)

                # 9. R1 员工资料在数据库中被直接删除 -> EXPORT_STALE(rows_changed)
                async def _delete_r1_employee_row() -> None:
                    pool = TenantEnginePool()
                    eng = create_platform_engine(p_url)
                    fac = create_platform_session_factory(eng)
                    try:
                        async with (
                            fac() as p_s,
                            open_tenant_session(tenant_a.tenant_id, platform_session=p_s, engine_pool=pool) as t_s,
                        ):
                            await t_s.execute(delete(EmployeeDepartment).where(EmployeeDepartment.employee_id == r1_id))
                            await t_s.execute(
                                delete(EmployeeRoleAssignment).where(EmployeeRoleAssignment.employee_id == r1_id)
                            )
                            await t_s.execute(delete(Employee).where(Employee.id == r1_id))
                            await t_s.commit()
                    finally:
                        await pool.dispose_all()
                        await eng.dispose()

                asyncio.run(_delete_r1_employee_row())
                r_rows_changed = client.get(
                    f"/api/v1/tenant/users/exports/{r1_export_id}/file",
                    headers=_auth(tok_zm),
                )
                assert r_rows_changed.status_code == 409
                assert r_rows_changed.json()["code"] == ErrorCode.EXPORT_STALE
                assert r_rows_changed.json()["detail"] == {"reason": "rows_changed"}

                # 10. 核验 data_access 审计全覆盖，且审计与日志全文零手机号原值、零物理文件路径泄露
                async def _verify_export_audits() -> None:
                    pool = TenantEnginePool()
                    eng = create_platform_engine(p_url)
                    fac = create_platform_session_factory(eng)
                    try:
                        async with (
                            fac() as p_s,
                            open_tenant_session(tenant_a.tenant_id, platform_session=p_s, engine_pool=pool) as t_s,
                        ):
                            events = list(
                                (
                                    await t_s.execute(
                                        select(TenantAuditEvent).where(TenantAuditEvent.category == "data_access")
                                    )
                                )
                                .scalars()
                                .all()
                            )
                            actions = {ev.action for ev in events}
                            assert TenantAuditAction.EXPORT_CREATED.value in actions
                            assert TenantAuditAction.EXPORT_GENERATED.value in actions
                            assert TenantAuditAction.EXPORT_DOWNLOADED.value in actions
                            assert TenantAuditAction.EXPORT_DOWNLOAD_DENIED.value in actions

                            denied_reasons = {
                                ev.denied_reason
                                for ev in events
                                if ev.action == TenantAuditAction.EXPORT_DOWNLOAD_DENIED.value
                            }
                            assert {"expired", "authorization_changed", "rows_changed"}.issubset(denied_reasons)

                            serialized_audits = json.dumps([ev.detail for ev in events], ensure_ascii=False)
                            assert "13800138001" not in serialized_audits
                            assert "13800138002" not in serialized_audits
                            assert str(storage_dir) not in serialized_audits
                            assert "tenants/" not in serialized_audits
                    finally:
                        await pool.dispose_all()
                        await eng.dispose()

                asyncio.run(_verify_export_audits())
                assert "13800138001" not in caplog.text
                assert str(storage_dir) not in caplog.text
                assert ".xlsx" not in caplog.text or "exports/" not in caplog.text
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_export_text_round_trip_and_failed_workbook_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import tempfile

    from openpyxl import Workbook

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))

    def render() -> bytes:
        return exports_service.render_xlsx_bytes(
            sheet_title="字面文本", watermark_text="=水印", headers=["=标题", "电话"], rows=[["=1+2\x01", "00123"]]
        )

    sheet = load_workbook(io.BytesIO(render()), data_only=False).active
    assert sheet is not None
    assert [sheet[pos].value for pos in ("A1", "A2", "A3", "B3")] == ["=水印", "=标题", "=1+2", "00123"]
    assert all(sheet[pos].data_type == "s" for pos in ("A1", "A2", "A3", "B3"))
    for mark in (sheet.oddHeader, sheet.evenHeader, sheet.oddFooter, sheet.evenFooter):
        assert mark.center.text == "=水印"
    assert not list(tmp_path.iterdir())

    def fail_save(*_args: object) -> None:
        raise OSError("模拟写出失败")

    monkeypatch.setattr(Workbook, "save", fail_save)
    with pytest.raises(OSError, match="模拟写出失败"):
        render()
    assert not list(tmp_path.iterdir())


def test_export_partial_snapshot_rollback_and_retry(
    platform_admin_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """两行一批。第二批中断、超限或取消时已写的快照必须一并回滚，取消的任务可续跑。"""
    import tempfile
    from collections.abc import Mapping

    from sqlalchemy.ext.asyncio import AsyncSession

    from app.auth import TenantContext
    from app.modules.users.schemas import ListEmployeesQuery
    from app.modules.users.service import EmployeeExportDataSource

    monkeypatch.setattr(exports_service, "get_export_sync_max_rows", lambda: 1)
    monkeypatch.setattr(exports_service, "_EXPORT_BATCH_SIZE", 2)
    scratch = tmp_path / "workbooks"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    with temporary_platform_database(platform_admin_url) as (_, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        tenant = sample.tenants["A"]
        settings = Settings(
            platform_database_url=SecretStr(p_url),
            token_signing_key=SecretStr(secrets.token_hex(32)),
            config_encryption_key=SecretStr(generate_encryption_key()),
            app_env=AppEnv.TEST,
            file_storage_root=tmp_path,
        )
        try:
            with TestClient(create_app(settings=settings), base_url="https://testserver") as client:
                token = _login_tenant(
                    client,
                    username=sample.accounts["张明"].username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant.tenant_id,
                )

                def enqueue() -> UUID:
                    response = client.post(
                        "/api/v1/tenant/users/exports",
                        headers=_auth(token),
                        json={"scope": "all_filtered", "query": {"member_status": "active", "keyword": "SUBJ_"}},
                    )
                    assert response.status_code == 202, response.text
                    assert response.json()["row_count"] == 3
                    return UUID(response.json()["export_id"])

                ids = [enqueue() for _ in range(3)]

                async def exercise() -> None:
                    pool = TenantEnginePool()
                    engine = create_platform_engine(p_url)
                    factory = create_platform_session_factory(engine)
                    original = EmployeeExportDataSource.fetch_eligible_rows_batch
                    try:
                        import_task_modules()
                        assert (
                            await relay_tenant_outbox(tenant.tenant_id, factory, engine_pool=pool)
                        ).relayed_count == 3

                        async def check_attempt(mode: str, job_id: UUID) -> None:
                            seen = []
                            unfinished = []
                            calls = 0
                            stmt = (
                                select(ExportSnapshotRow.row_index)
                                .where(ExportSnapshotRow.export_job_id == job_id)
                                .order_by(ExportSnapshotRow.row_index)
                            )

                            async def fetch(
                                self: EmployeeExportDataSource,
                                ctx: TenantContext,
                                tenant_session: AsyncSession,
                                platform_session: AsyncSession,
                                query: ListEmployeesQuery,
                                *,
                                candidates: Mapping[UUID, UUID],
                            ) -> list[exports_service.ExportRowRecord]:
                                nonlocal calls
                                calls += 1
                                if calls == 2:
                                    seen.extend((await tenant_session.scalars(stmt)).all())
                                    unfinished.extend(scratch.iterdir())
                                    if mode == "error":
                                        raise OSError("第二批读取失败")
                                    if mode == "cancel":
                                        raise asyncio.CancelledError
                                return await original(
                                    self,
                                    ctx,
                                    tenant_session,
                                    platform_session,
                                    query,
                                    candidates=candidates,
                                )

                            async def execute() -> bool:
                                return await exports_service.execute_export_generate_task(
                                    platform_session_factory=factory,
                                    payload=ExportGeneratePayload(
                                        payload_version=1, tenant_id=tenant.tenant_id, export_id=job_id
                                    ),
                                    storage_root=tmp_path,
                                    engine_pool=pool,
                                )

                            with monkeypatch.context() as patch:
                                patch.setattr(EmployeeExportDataSource, "fetch_eligible_rows_batch", fetch)
                                if mode == "limit":
                                    # 估算后员工数增长，实际第二批突破上限。
                                    patch.setattr(
                                        EmployeeExportDataSource, "count_eligible_rows", AsyncMock(return_value=2)
                                    )
                                    patch.setattr(exports_service, "get_export_async_max_rows", lambda: 2)
                                if mode == "cancel":
                                    with pytest.raises(asyncio.CancelledError):
                                        await execute()
                                else:
                                    assert await execute() is (mode == "retry")
                            assert seen == [0, 1]
                            assert len(unfinished) == 1
                            assert not list(scratch.iterdir())
                            async with (
                                factory() as ps,
                                open_tenant_session(tenant.tenant_id, platform_session=ps, engine_pool=pool) as ts,
                            ):
                                job = await ts.get(ExportJob, job_id)
                                assert job is not None
                                assert job.status == {"cancel": "running", "retry": "ready"}.get(mode, "failed")
                                assert list(await ts.scalars(stmt)) == ([0, 1, 2] if mode == "retry" else [])
                                if mode == "limit":
                                    assert job.error_message == "行数超过上限，请缩小筛选条件后重试"
                                if mode != "retry":
                                    assert job.file_id is None
                                    assert not any(path.is_file() for path in tmp_path.rglob("*"))

                        for mode, job_id in zip(("error", "limit", "cancel", "retry"), [*ids, ids[-1]], strict=True):
                            await check_attempt(mode, job_id)
                    finally:
                        await pool.dispose_all()
                        await engine.dispose()

                asyncio.run(exercise())
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


@pytest.mark.parametrize("change", ["enter", "move_first", "move_middle", "disable", "transfer", "partial"])
def test_export_order_during_concurrent_changes(
    change: str, platform_admin_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """独立事务在两批之间或首批复核前改变排序或资格。快照与文件必须逐行一致。"""
    from collections.abc import Mapping

    from sqlalchemy import update
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.auth import TenantContext
    from app.db.platform.tenants import TenantMembership, TenantMembershipStatus
    from app.modules.users.schemas import ListEmployeesQuery
    from app.modules.users.service import EmployeeExportDataSource

    monkeypatch.setattr(exports_service, "_EXPORT_BATCH_SIZE", 2 if change == "partial" else 1)
    with temporary_platform_database(platform_admin_url) as (_, url):
        sample = asyncio.run(build_golden_sample(url))
        tenant = sample.tenants["A"]
        tenant_id = tenant.tenant_id
        settings = Settings(
            platform_database_url=SecretStr(url),
            token_signing_key=SecretStr(secrets.token_hex(32)),
            config_encryption_key=SecretStr(generate_encryption_key()),
            app_env=AppEnv.TEST,
            file_storage_root=tmp_path,
        )
        ids = {name: sample.accounts[name].employee_ids_by_tenant["A"] for name in ("陈静", "李华", "张明")}
        original = EmployeeExportDataSource.fetch_eligible_rows_batch
        changed = False

        async def fetch(
            self: EmployeeExportDataSource,
            ctx: TenantContext,
            tenant_session: AsyncSession,
            platform_session: AsyncSession,
            query: ListEmployeesQuery,
            *,
            candidates: Mapping[UUID, UUID],
        ) -> list[exports_service.ExportRowRecord]:
            nonlocal changed

            async def read_batch() -> list[exports_service.ExportRowRecord]:
                return await original(self, ctx, tenant_session, platform_session, query, candidates=candidates)

            if changed:
                return await read_batch()
            if change == "partial":
                assert list(candidates) == [ids["陈静"], ids["李华"]]
                batch = None
            else:
                batch = await read_batch()
                assert [row.object_id for row in batch] == [ids["陈静"]]
            pool = TenantEnginePool()
            engine = create_platform_engine(url)
            try:
                async with (
                    create_platform_session_factory(engine)() as ps,
                    open_tenant_session(tenant_id, platform_session=ps, engine_pool=pool) as ts,
                ):
                    await ts.execute(text("SET LOCAL lock_timeout = '2s'"))
                    if change in {"disable", "partial"}:
                        await ps.execute(
                            update(TenantMembership)
                            .where(
                                TenantMembership.tenant_id == tenant_id,
                                TenantMembership.account_id == sample.accounts["李华"].account_id,
                            )
                            .values(status=TenantMembershipStatus.DISABLED)
                        )
                        await ps.commit()
                    else:
                        if change == "transfer":
                            stmt = (
                                update(Employee)
                                .where(Employee.id == ids["李华"])
                                .values(primary_department_id=tenant.departments["sales_2"])
                            )
                        else:
                            target, new_no = {
                                "enter": (tenant.records["R1"], "SUBJ_A"),
                                "move_first": (ids["陈静"], "SUBJ_ZZ"),
                                "move_middle": (ids["李华"], "SUBJ_ZZ"),
                            }[change]
                            stmt = update(Employee).where(Employee.id == target).values(employee_no=new_no)
                        await ts.execute(stmt)
                        await ts.commit()
                    changed = True
            finally:
                await pool.dispose_all()
                await engine.dispose()
            if batch is None:
                batch = await read_batch()
                assert [row.object_id for row in batch] == [ids["陈静"]]
            return batch

        async def snapshots(job_id: UUID) -> list[tuple[int, UUID]]:
            pool = TenantEnginePool()
            engine = create_platform_engine(url)
            try:
                async with (
                    create_platform_session_factory(engine)() as ps,
                    open_tenant_session(tenant_id, platform_session=ps, engine_pool=pool) as ts,
                ):
                    result = await ts.execute(
                        select(ExportSnapshotRow)
                        .where(ExportSnapshotRow.export_job_id == job_id)
                        .order_by(ExportSnapshotRow.row_index)
                    )
                    rows = result.scalars().all()
                    for row in rows:
                        assert row.domain_id == tenant.departments["sales_1"]
                        assert row.field_levels == {FIELD_EMPLOYEE_PHONE: "plain"}
                    return [(row.row_index, row.object_id) for row in rows]
            finally:
                await pool.dispose_all()
                await engine.dispose()

        monkeypatch.setattr(EmployeeExportDataSource, "fetch_eligible_rows_batch", fetch)
        try:
            with TestClient(create_app(settings=settings), base_url="https://testserver") as client:
                token = _login_tenant(
                    client,
                    username=sample.accounts["张明"].username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_id,
                )
                api = "/api/v1/tenant/users/exports"
                response = client.post(
                    api,
                    headers=_auth(token),
                    json={"scope": "all_filtered", "query": {"member_status": "active", "keyword": "SUBJ_"}},
                )
                assert response.status_code == 201, response.text
                assert changed
                job_id = UUID(response.json()["export_id"])
                download = client.get(f"{api}/{job_id}/file", headers=_auth(token))
                assert download.status_code == 200
                expected = (
                    ["陈静", "张明"] if change in {"disable", "transfer", "partial"} else ["陈静", "李华", "张明"]
                )
                rows = _parse_xlsx(download.content)[-1]
                assert [row[1] for row in rows] == expected
                assert rows[-1][0] == "SUBJ_ZM"
                if change == "move_middle":
                    assert rows[1][0] == "SUBJ_ZZ"
                assert response.json()["row_count"] == len(expected)
                assert asyncio.run(snapshots(job_id)) == [(index, ids[name]) for index, name in enumerate(expected)]
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))
