"""跨部门权限黄金验收样表接口级与数据范围测试（INV-4 / INV-5）。"""

import asyncio
import secrets
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import pytest
from fastapi import APIRouter, Depends, FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.dialects import postgresql

from app.auth import (
    TenantContext,
    apply_field_policy,
    authorize_record,
    scope_filter,
    scope_filter_all,
)
from app.auth.field_policy import FIELD_EMPLOYEE_PHONE
from app.auth.guard import TenantContextDep, enforce_route_policy
from app.auth.permissions import USER_EMPLOYEE_EDIT, USER_EMPLOYEE_EXPORT, USER_EMPLOYEE_READ
from app.auth.routes import RouteCategory, route_policy
from app.core.deps import TenantReadSession
from app.core.errors import ErrorCode
from app.core.secret_box import generate_encryption_key
from app.core.settings import AppEnv, Settings
from app.db.tenant.employees import Employee
from app.main import create_app
from app.tenancy import dispose_all_tenant_engines
from tests.conftest import TEST_STORAGE_ROOT, temporary_platform_database
from tests.fixtures.permission_matrix_sample import (
    DELEGATION_CASES,
    EXPECTED_EXPORT_ELIGIBLE,
    EXPECTED_LAYER1,
    Expect,
    GoldenSample,
    build_golden_sample,
    cleanup_golden_sample,
)

_TARGET_EMPLOYEE_NOS = ("R1", "R2", "R3", "R4")


@dataclass(frozen=True, slots=True)
class _GoldenEnv:
    sample: GoldenSample
    app: FastAPI


def _mount_golden_probe_router(app: FastAPI) -> None:
    router = APIRouter(prefix="/api/v1", dependencies=[Depends(enforce_route_policy)])

    @router.get(
        "/tenant/probe/golden",
        operation_id="probeTenantGoldenMatrix",
        openapi_extra=route_policy(RouteCategory.TENANT, USER_EMPLOYEE_READ),
    )
    async def probe_golden(
        ctx: TenantContextDep,
        db: TenantReadSession,
    ) -> dict[str, Any]:
        assert isinstance(ctx, TenantContext)
        read_expr = scope_filter(
            ctx,
            USER_EMPLOYEE_READ,
            domain_column=Employee.primary_department_id,
            owner_column=Employee.id,
        )
        rows = list(
            (
                await db.execute(
                    select(Employee)
                    .where(Employee.employee_no.in_(_TARGET_EMPLOYEE_NOS))
                    .where(read_expr)
                    .order_by(Employee.employee_no.asc())
                )
            )
            .scalars()
            .all()
        )
        items: dict[str, dict[str, object]] = {}
        for row in rows:
            assert row.employee_no is not None
            assert row.primary_department_id is not None
            masked_record = apply_field_policy(
                ctx,
                {"phone": row.phone},
                {"phone": FIELD_EMPLOYEE_PHONE},
                domain_id=row.primary_department_id,
                owner_employee_id=row.id,
            )
            items[row.employee_no] = {
                "edit": authorize_record(
                    ctx,
                    USER_EMPLOYEE_EDIT,
                    domain_id=row.primary_department_id,
                    owner_employee_id=row.id,
                ),
                "export": authorize_record(
                    ctx,
                    USER_EMPLOYEE_EXPORT,
                    domain_id=row.primary_department_id,
                    owner_employee_id=row.id,
                ),
                "phone": masked_record["phone"],
            }

        export_expr = scope_filter_all(
            ctx,
            [USER_EMPLOYEE_READ, USER_EMPLOYEE_EXPORT],
            domain_column=Employee.primary_department_id,
            owner_column=Employee.id,
        )
        compiled_export_sql = str(export_expr.compile(dialect=postgresql.dialect())).strip().lower()
        export_rows = list(
            (
                await db.execute(
                    select(Employee.employee_no)
                    .where(Employee.employee_no.in_(_TARGET_EMPLOYEE_NOS))
                    .where(export_expr)
                    .order_by(Employee.employee_no.asc())
                )
            )
            .scalars()
            .all()
        )
        return {
            "items": items,
            "export_eligible": [str(no) for no in export_rows if no is not None],
            "export_compiled_is_false": compiled_export_sql == "false",
        }

    app.include_router(router)


@pytest.fixture(scope="module")
def golden_env(platform_admin_url: str) -> Iterator[_GoldenEnv]:
    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        settings = Settings(
            platform_database_url=SecretStr(p_url),
            token_signing_key=SecretStr(secrets.token_hex(32)),
            config_encryption_key=SecretStr(generate_encryption_key()),
            app_env=AppEnv.TEST,
            file_storage_root=TEST_STORAGE_ROOT,
        )
        probe_app = create_app(settings=settings)
        _mount_golden_probe_router(probe_app)
        try:
            yield _GoldenEnv(sample=sample, app=probe_app)
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def _login_and_enter_tenant(
    client: TestClient,
    *,
    username: str,
    password: str,
    tenant_id_str: str,
) -> str:
    login_resp = client.post("/api/v1/session/login", json={"login": username, "password": password})
    assert login_resp.status_code == 200, login_resp.text
    pending_token = str(login_resp.json()["access_token"])

    enter_resp = client.post(
        "/api/v1/session/tenant",
        headers={"Authorization": f"Bearer {pending_token}"},
        json={"tenant_id": tenant_id_str},
    )
    assert enter_resp.status_code == 200, enter_resp.text
    return str(enter_resp.json()["access_token"])


def test_inv4_and_inv5_golden_layer1_matrix_export_eligibility_and_tenant_switch_stale_token(
    golden_env: _GoldenEnv,
) -> None:
    """INV-4 & INV-5：逐格核对全部 6 组（主体, 租户）的可见行、操作权、手机号脱敏、导出资格交集及切换租户旧令牌失效。"""
    sample = golden_env.sample
    assert len(DELEGATION_CASES) == 1
    assert DELEGATION_CASES[0].delegate == "赵磊"
    assert DELEGATION_CASES[0].delegator == "王芳"

    # 1) 对前 4 名单租户主体逐一真实登录 -> enterTenant(A) -> 请求探针核对
    for label in ("张明", "李华", "赵磊", "王芳"):
        acc = sample.accounts[label]
        tenant_a = sample.tenants["A"]
        with TestClient(golden_env.app, base_url="https://testserver") as client:
            tok = _login_and_enter_tenant(
                client,
                username=acc.username,
                password=acc.password,
                tenant_id_str=str(tenant_a.tenant_id),
            )
            resp = client.get("/api/v1/tenant/probe/golden", headers={"Authorization": f"Bearer {tok}"})
            assert resp.status_code == 200, f"{label}@A unexpected status: {resp.text}"
            body = resp.json()
            observed_items: dict[str, dict[str, object]] = body["items"]

            expected_cells = EXPECTED_LAYER1[(label, "A")]
            for rec_no in _TARGET_EMPLOYEE_NOS:
                exp: Expect = expected_cells[rec_no]
                if not exp.visible:
                    assert rec_no not in observed_items, f"{label}@A 不应看到记录 {rec_no}：{observed_items}"
                else:
                    assert rec_no in observed_items, f"{label}@A 应看到记录 {rec_no}：{observed_items}"
                    assert observed_items[rec_no] == {
                        "edit": exp.edit,
                        "export": exp.export,
                        "phone": exp.phone,
                    }, f"{label}@A 记录 {rec_no} 逐域判定不匹配"

            expected_exports = EXPECTED_EXPORT_ELIGIBLE[(label, "A")]
            assert frozenset(body["export_eligible"]) == expected_exports, f"{label}@A 导出资格集合不匹配"
            if not expected_exports:
                assert body["export_compiled_is_false"] is True, f"{label}@A 空导出范围应编译为 SQL false"

    # 2) 陈静跨租户流转：enterTenant(A) 核对 A -> enterTenant(B) 核对 B -> 切换前旧令牌返回 AUTH_SESSION_STALE
    cj = sample.accounts["陈静"]
    tenant_a = sample.tenants["A"]
    tenant_b = sample.tenants["B"]
    with TestClient(golden_env.app, base_url="https://testserver") as cj_client:
        tok_a = _login_and_enter_tenant(
            cj_client,
            username=cj.username,
            password=cj.password,
            tenant_id_str=str(tenant_a.tenant_id),
        )
        resp_a = cj_client.get("/api/v1/tenant/probe/golden", headers={"Authorization": f"Bearer {tok_a}"})
        assert resp_a.status_code == 200, resp_a.text
        body_a = resp_a.json()
        assert set(body_a["items"].keys()) == {"R1"}
        assert body_a["items"]["R1"] == {
            "edit": True,
            "export": True,
            "phone": "13800138001",
        }
        assert frozenset(body_a["export_eligible"]) == EXPECTED_EXPORT_ELIGIBLE[("陈静", "A")]

        # 同一会话切换到租户 B
        enter_b = cj_client.post(
            "/api/v1/session/tenant",
            headers={"Authorization": f"Bearer {tok_a}"},
            json={"tenant_id": str(tenant_b.tenant_id)},
        )
        assert enter_b.status_code == 200, enter_b.text
        tok_b = str(enter_b.json()["access_token"])

        resp_b = cj_client.get("/api/v1/tenant/probe/golden", headers={"Authorization": f"Bearer {tok_b}"})
        assert resp_b.status_code == 200, resp_b.text
        body_b = resp_b.json()
        assert set(body_b["items"].keys()) == {"R4"}
        assert body_b["items"]["R4"] == {
            "edit": False,
            "export": False,
            "phone": None,
        }
        assert frozenset(body_b["export_eligible"]) == EXPECTED_EXPORT_ELIGIBLE[("陈静", "B")]
        assert body_b["export_compiled_is_false"] is True

        # 切换前的旧访问令牌再次请求必须返回 401 AUTH_SESSION_STALE
        resp_stale = cj_client.get("/api/v1/tenant/probe/golden", headers={"Authorization": f"Bearer {tok_a}"})
        assert resp_stale.status_code == 401
        assert resp_stale.json()["code"] == ErrorCode.AUTH_SESSION_STALE
