"""租户审批中心按 approval:request:read 数据范围可见（C-10）。

审批单归属发起人当前主部门：读权限覆盖全部部门的主体看到全租户审批单，部门域主体只看到发起人主部门
在其授权域内的审批单；列表、详情与批准 / 拒绝 / 撤回共用同一可见条件，状态筛选、计数与分页都在 SQL 完成。
"""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select

from app.auth.permissions import APPROVAL_REQUEST_READ
from app.core.secret_box import generate_encryption_key
from app.core.settings import AppEnv, FileDeliveryMode, Settings
from app.db.platform.approvals import (
    ApprovalAction,
    ApprovalMode,
    ApprovalScope,
    ApprovalStatus,
    HighRiskApproval,
)
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.tenant.employees import Employee
from app.db.tenant.rbac import EmployeeRoleAssignment, Role, RolePermission, TenantDataScopeType
from app.main import create_app
from app.tenancy import TenantEnginePool, dispose_all_tenant_engines, open_tenant_session
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import (
    GOLDEN_ACCOUNT_PASSWORD,
    GoldenTenantSample,
    build_golden_sample,
    cleanup_golden_sample,
)

# 审批单标签 → (发起人, 状态, 创建时间距今小时数)；发起人主部门：admin=root、R1=sales_1、R2=sales_2、R3=finance
_APPROVAL_SPECS: tuple[tuple[str, str, ApprovalStatus, int], ...] = (
    ("A1", "admin", ApprovalStatus.PENDING, 1),
    ("A2", "R1", ApprovalStatus.PENDING, 2),
    ("A3", "R1", ApprovalStatus.EXECUTED, 3),
    ("A4", "R2", ApprovalStatus.PENDING, 30),  # 已过有效期仍为 pending，有效状态按 expired 计
    ("A5", "R2", ApprovalStatus.REJECTED, 40),
    ("A6", "R3", ApprovalStatus.EXECUTED, 50),
)
_ALL = ("A1", "A2", "A3", "A4", "A5", "A6")
# 赵磊在华东大区（含下级 sales_1、sales_2）持有审批读权限
_EAST = ("A2", "A3", "A4", "A5")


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


@dataclass(frozen=True, slots=True)
class _ApprovalWorld:
    client: TestClient
    admin_tok: str
    zhao_tok: str
    ids: dict[str, UUID]
    labels: dict[str, str]


async def _seed(db_url: str, tenant_a: GoldenTenantSample, *, zhao_employee_id: UUID) -> dict[str, UUID]:
    """给赵磊挂华东大区及以下的审批读角色，并直接写入 6 张不同发起部门与状态的租户审批单。"""
    engine = create_platform_engine(db_url)
    factory = create_platform_session_factory(engine)
    local_pool = TenantEnginePool()
    try:
        async with (
            factory() as p_sess,
            open_tenant_session(tenant_a.tenant_id, platform_session=p_sess, engine_pool=local_pool) as t_sess,
            t_sess.begin(),
        ):
            role = Role(
                id=uuid4(),
                code="c10_approval_viewer",
                name="华东审批查看员",
                data_scope_type=TenantDataScopeType.DEPARTMENT_AND_BELOW.value,
            )
            t_sess.add(role)
            await t_sess.flush()
            t_sess.add(RolePermission(role_id=role.id, permission_code=APPROVAL_REQUEST_READ))
            t_sess.add(
                EmployeeRoleAssignment(
                    id=uuid4(),
                    employee_id=zhao_employee_id,
                    role_id=role.id,
                    department_id=tenant_a.departments["east"],
                )
            )
            emp_rows = (
                await t_sess.execute(
                    select(Employee.id, Employee.account_id).where(
                        Employee.id.in_([tenant_a.records[r] for r in ("R1", "R2", "R3")])
                        | (Employee.account_id == tenant_a.initial_admin_account_id)
                    )
                )
            ).all()
        initiators: dict[str, tuple[UUID, UUID]] = {}
        for emp_id, acc_id in emp_rows:
            label = next((r for r in ("R1", "R2", "R3") if tenant_a.records[r] == emp_id), "admin")
            assert acc_id is not None
            initiators[label] = (acc_id, emp_id)

        now = datetime.now(UTC)
        ids: dict[str, UUID] = {}
        async with factory() as p_sess, p_sess.begin():
            for label, initiator, status, hours_ago in _APPROVAL_SPECS:
                acc_id, emp_id = initiators[initiator]
                created_at = now - timedelta(hours=hours_ago)
                approval = HighRiskApproval(
                    id=uuid4(),
                    scope=ApprovalScope.TENANT.value,
                    tenant_id=tenant_a.tenant_id,
                    tenant_code=tenant_a.code,
                    tenant_name=tenant_a.name,
                    action=ApprovalAction.TENANT_FULL_EXPORT.value,
                    mode=ApprovalMode.TENANT_DUAL.value,
                    status=status.value,
                    target_key=f"{tenant_a.tenant_id}:c10-{label}",
                    target_snapshot={"data_source": "users.employees"},
                    payload={"data_source": "users.employees", "initiator_employee_id": str(emp_id)},
                    reason=f"C-10 数据范围样本 {label}",
                    initiator_account_id=acc_id,
                    initiator_employee_id=emp_id,
                    available_approver_count_at_creation=2,
                    created_at=created_at,
                    expires_at=created_at + timedelta(hours=24),
                    version=1,
                )
                p_sess.add(approval)
                ids[label] = approval.id
        return ids
    finally:
        await local_pool.dispose_all()
        await dispose_all_tenant_engines()
        await engine.dispose()


@pytest.fixture(scope="module")
def approval_world(platform_admin_url: str, tmp_path_factory: pytest.TempPathFactory) -> Iterator[_ApprovalWorld]:
    storage_root = tmp_path_factory.mktemp("approval-scope-storage").resolve()
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        sample = asyncio.run(build_golden_sample(db_url))
        tenant_a = sample.tenants["A"]
        zhao = sample.accounts["赵磊"]
        try:
            ids = asyncio.run(_seed(db_url, tenant_a, zhao_employee_id=zhao.employee_ids_by_tenant["A"]))
            app = create_app(settings=_build_settings(db_url, storage_root))
            with TestClient(app, base_url="https://testserver") as client:
                admin_tok = _login_tenant(
                    client, username=tenant_a.initial_admin_username, tenant_id=tenant_a.tenant_id
                )
                zhao_tok = _login_tenant(client, username=zhao.username, tenant_id=tenant_a.tenant_id)
                yield _ApprovalWorld(
                    client=client,
                    admin_tok=admin_tok,
                    zhao_tok=zhao_tok,
                    ids=ids,
                    labels={str(v): k for k, v in ids.items()},
                )
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def _list(w: _ApprovalWorld, token: str, **params: str | int) -> tuple[list[str], int]:
    r_list = w.client.get("/api/v1/tenant/approvals", headers=_auth(token), params=params)
    assert r_list.status_code == 200, r_list.text
    body = r_list.json()
    return [w.labels[it["approval_id"]] for it in body["items"]], int(body["total"])


def test_tenant_wide_viewer_lists_all_approvals_with_sql_pagination(approval_world: _ApprovalWorld) -> None:
    """根部门租户管理员的读范围覆盖全部部门：看到全部 6 张单，分页按创建时间倒序且总数正确。"""
    w = approval_world
    assert _list(w, w.admin_tok, page_size=200) == (list(_ALL), 6)
    assert _list(w, w.admin_tok, page=1, page_size=4) == (["A1", "A2", "A3", "A4"], 6)
    assert _list(w, w.admin_tok, page=2, page_size=4) == (["A5", "A6"], 6)
    assert _list(w, w.admin_tok, page=3, page_size=4) == ([], 6)


def test_tenant_wide_viewer_status_and_mine_filters_count_in_sql(approval_world: _ApprovalWorld) -> None:
    """有效状态（到期未决按 expired）、我发起的、待我审批的筛选结果与总数一致。"""
    w = approval_world
    assert _list(w, w.admin_tok, status="pending") == (["A1", "A2"], 2)
    assert _list(w, w.admin_tok, status="expired") == (["A4"], 1)
    assert _list(w, w.admin_tok, status="executed") == (["A3", "A6"], 2)
    assert _list(w, w.admin_tok, status="executed", page=2, page_size=1) == (["A6"], 2)
    assert _list(w, w.admin_tok, mine="initiated") == (["A1"], 1)
    # 自己发起的 A1 不可自审，过期的 A4 不再待审
    assert _list(w, w.admin_tok, mine="to_review") == (["A2"], 1)


def test_department_scoped_viewer_lists_only_in_scope_approvals(approval_world: _ApprovalWorld) -> None:
    """华东大区域的查看者只看到发起人主部门在 sales_1 / sales_2 的单，计数与分页随之收窄。"""
    w = approval_world
    assert _list(w, w.zhao_tok, page_size=200) == (list(_EAST), 4)
    assert _list(w, w.zhao_tok, page=2, page_size=3) == (["A5"], 4)
    assert _list(w, w.zhao_tok, status="pending") == (["A2"], 1)
    assert _list(w, w.zhao_tok, status="expired") == (["A4"], 1)
    assert _list(w, w.zhao_tok, status="executed") == (["A3"], 1)
    assert _list(w, w.zhao_tok, mine="initiated") == ([], 0)
    # 非租户管理员没有复核资格
    assert _list(w, w.zhao_tok, mine="to_review") == ([], 0)


@pytest.mark.parametrize("label", ["A1", "A6"])
def test_department_scoped_viewer_cannot_reach_out_of_scope_approval_by_id(
    approval_world: _ApprovalWorld, label: str
) -> None:
    """越域单凭 ID 读详情、批准、拒绝、撤回一律按不存在处理。"""
    w = approval_world
    approval_id = w.ids[label]
    headers = _auth(w.zhao_tok)
    r_detail = w.client.get(f"/api/v1/tenant/approvals/{approval_id}", headers=headers)
    assert r_detail.status_code == 404, r_detail.text
    for verb in ("approve", "reject", "cancel"):
        r_write = w.client.post(f"/api/v1/tenant/approvals/{approval_id}/{verb}", headers=headers, json={"version": 1})
        assert r_write.status_code == 404, (verb, r_write.text)
    # 租户管理员仍可读到同一张单
    r_admin = w.client.get(f"/api/v1/tenant/approvals/{approval_id}", headers=_auth(w.admin_tok))
    assert r_admin.status_code == 200, r_admin.text


def test_department_scoped_viewer_reads_in_scope_approval_detail(approval_world: _ApprovalWorld) -> None:
    w = approval_world
    r_detail = w.client.get(f"/api/v1/tenant/approvals/{w.ids['A2']}", headers=_auth(w.zhao_tok))
    assert r_detail.status_code == 200, r_detail.text
    body = r_detail.json()
    assert body["status"] == "pending"
    assert body["can_approve"] is False
