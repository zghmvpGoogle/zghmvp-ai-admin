"""分析项目、独立分析、五级数据授权、跨项目/跨租户隔离与存量迁移全链路测试（P1-04 / #311）。"""

import asyncio
import base64
import secrets
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.auth.analysis_access import evaluate_dataset_access
from app.auth.authorization import TenantContext, load_tenant_grants
from app.auth.permissions import (
    ANALYSIS_CANVAS_EXECUTE,
    ANALYSIS_CANVAS_MANAGE,
    ANALYSIS_CANVAS_READ,
    ANALYSIS_DATASET_MANAGE,
    ANALYSIS_DATASET_READ,
    ORG_DEPARTMENT_READ,
)
from app.core.secret_box import SecretBox, build_secret_aad, generate_encryption_key
from app.db.tenant.analysis import (
    AnalysisDataset,
    AnalysisDatasetPolicy,
    DatasetRowScopeMode,
    DatasetScopeMigrationStatus,
)
from app.db.tenant.data_sources import DataSourceDbKind, DataSourceSslMode, DataSourceStatus, TenantDataSource
from app.db.tenant.departments import Department, DepartmentClosure
from app.db.tenant.employees import Employee, EmployeeType
from app.db.tenant.object_grants import (
    ObjectGrant,
    ObjectGrantAccessLevel,
    ObjectGrantGranteeType,
    ObjectGrantObjectType,
)
from app.db.tenant.rbac import (
    EmployeeRoleAssignment,
    PermissionCatalog,
    PermissionCatalogStatus,
    Role,
    RolePermission,
    TenantDataScopeType,
)
from app.main import create_app
from app.modules.analysis.migration_preflight import (
    PermissionBaselineExpectation,
    compare_permission_baseline,
)
from app.modules.analysis.schemas import DatasetDefinition
from app.modules.analysis.validation import external_view
from app.tenancy.migration_engine import create_migration_sync_engine
from app.tenancy.schema_version import DEFAULT_ALEMBIC_INI, TENANT_ALEMBIC_SECTION, load_alembic_config
from tests.api.test_analysis_chat import ANALYSIS
from tests.api.test_data_sources import _auth, _login_tenant, _make_settings, _temporary_external_pg_db
from tests.conftest import TEST_CONFIG_ENCRYPTION_KEY, temporary_platform_database
from tests.fixtures.permission_matrix_sample import build_golden_sample, cleanup_golden_sample
from tests.support.pg import temporary_tenant_database as create_raw_tenant_db


def _to_async_url(sync_url: str) -> str:
    return make_url(sync_url).set(drivername="postgresql+psycopg").render_as_string(hide_password=False)


def _grant_tenant_role(
    tenant_db_url: str,
    *,
    employee_id: UUID,
    department_id: UUID,
    permission_codes: list[str],
    data_scope_type: TenantDataScopeType = TenantDataScopeType.DEPARTMENT,
    seed_catalog: bool = False,
) -> None:
    engine = create_engine(tenant_db_url, poolclass=NullPool)
    try:
        with engine.begin() as conn:
            if seed_catalog:
                for perm in permission_codes:
                    conn.execute(
                        sa.insert(PermissionCatalog).values(
                            code=perm,
                            module=perm.split(":")[0],
                            name=perm,
                            status=PermissionCatalogStatus.ACTIVE.value,
                        )
                    )
            role_id = uuid4()
            code = f"p1_04_{role_id.hex[:8]}"
            conn.execute(
                sa.insert(Role).values(
                    id=role_id,
                    code=code,
                    name=f"测试角色_{role_id.hex[:6]}",
                    is_builtin=False,
                    data_scope_type=data_scope_type.value,
                    version=1,
                )
            )
            for perm in permission_codes:
                conn.execute(
                    sa.insert(RolePermission).values(
                        role_id=role_id,
                        permission_code=perm,
                    )
                )
            conn.execute(
                sa.insert(EmployeeRoleAssignment).values(
                    id=uuid4(),
                    employee_id=employee_id,
                    role_id=role_id,
                    department_id=department_id,
                )
            )
            conn.execute(sa.text("UPDATE policy_version SET version = version + 1"))
    finally:
        engine.dispose()


def test_projects_five_level_policies_cross_project_field_and_tenant_isolation(
    platform_admin_url: str,
) -> None:
    """覆盖 #311：项目成员角色、独立分析、整表/区域限行、字段 hide/mask 越权、撤权、跨项目与跨租户隔离。"""
    ext_db_name = f"ext_p104_{uuid4().hex[:8]}"
    with (
        temporary_platform_database(platform_admin_url) as (_, url),
        _temporary_external_pg_db(
            platform_admin_url,
            db_name=ext_db_name,
            init_sql=[
                (
                    "CREATE TABLE market_quotes ("
                    "dept_id TEXT NOT NULL, "
                    "city TEXT NOT NULL, "
                    "store TEXT NOT NULL, "
                    "price NUMERIC(10, 2) NOT NULL)"
                )
            ],
        ) as (biz_host, biz_port, biz_db, biz_user, biz_pass),
    ):
        sample = asyncio.run(build_golden_sample(url))
        tenant_a = sample.tenants["A"]
        tenant_b = sample.tenants["B"]
        tenant_a_db_url = make_url(url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
        settings = _make_settings(url, secrets.token_hex(32), generate_encryption_key())

        dept_sales_1 = tenant_a.departments["sales_1"]
        dept_sales_2 = tenant_a.departments["sales_2"]

        # 写入门店金标准数据 + 异地华南二城记录（带真实部门 ID 满足当前建集过渡契约；用管理员连接写入，只读角色仅查询）
        ext_admin_url = make_url(platform_admin_url).set(database=biz_db)
        ext_engine = create_engine(ext_admin_url, poolclass=NullPool)
        try:
            with ext_engine.begin() as conn:
                conn.exec_driver_sql(
                    "INSERT INTO market_quotes (dept_id, city, store, price) VALUES "
                    f"('{dept_sales_1}', '华东一城', '甲店旗舰', 10.0), "
                    f"('{dept_sales_1}', '华东一城', '甲店旗舰', 20.0), "
                    f"('{dept_sales_1}', '华东一城', '乙店标准', 30.0), "
                    f"('{dept_sales_2}', '华南二城', '丙店异地', 90.0)"
                )
        finally:
            ext_engine.dispose()

        # 给李华与赵磊（均无 ORG_DEPARTMENT_READ）授予分析读写执行权，验证无部门读权可按区域策略分析外表
        analyst_acc = sample.accounts["李华"]
        other_acc = sample.accounts["赵磊"]
        analyst_emp_id = analyst_acc.employee_ids_by_tenant["A"]
        other_emp_id = other_acc.employee_ids_by_tenant["A"]
        _grant_tenant_role(
            tenant_a_db_url,
            employee_id=analyst_emp_id,
            department_id=dept_sales_1,
            permission_codes=[
                ANALYSIS_DATASET_READ,
                ANALYSIS_CANVAS_READ,
                ANALYSIS_CANVAS_MANAGE,
                ANALYSIS_CANVAS_EXECUTE,
            ],
        )
        _grant_tenant_role(
            tenant_a_db_url,
            employee_id=other_emp_id,
            department_id=dept_sales_2,
            permission_codes=[
                ANALYSIS_DATASET_READ,
                ANALYSIS_CANVAS_READ,
                ANALYSIS_CANVAS_MANAGE,
                ANALYSIS_CANVAS_EXECUTE,
            ],
        )

        app = create_app(settings=settings)
        try:
            with TestClient(app, base_url="https://testserver") as client:
                admin_a = _auth(
                    _login_tenant(
                        client,
                        username=tenant_a.initial_admin_username,
                        tenant_id=tenant_a.tenant_id,
                    )
                )
                analyst_headers = _auth(
                    _login_tenant(
                        client,
                        username=analyst_acc.username,
                        tenant_id=tenant_a.tenant_id,
                    )
                )
                other_headers = _auth(
                    _login_tenant(
                        client,
                        username=other_acc.username,
                        tenant_id=tenant_a.tenant_id,
                    )
                )
                admin_b = _auth(
                    _login_tenant(
                        client,
                        username=tenant_b.initial_admin_username,
                        tenant_id=tenant_b.tenant_id,
                    )
                )

                # 1. 创建项目 A（分析师为 analyst）与项目 B（另一成员为 owner）
                p_a = client.post(
                    f"{ANALYSIS}/projects",
                    headers=admin_a,
                    json={
                        "name": "华东市场分析项目",
                        "members": [
                            {
                                "grantee_type": "employee",
                                "grantee_id": str(analyst_emp_id),
                                "role": "analyst",
                            }
                        ],
                    },
                )
                assert p_a.status_code == 200, p_a.text
                project_a_id = p_a.json()["id"]

                p_b = client.post(
                    f"{ANALYSIS}/projects",
                    headers=other_headers,
                    json={"name": "华南独立项目"},
                )
                assert p_b.status_code == 200, p_b.text
                project_b_id = p_b.json()["id"]

                # 跨项目访问项目 A 失败；跨租户（租户 B 管理员）访问租户 A 项目失败
                assert client.get(f"{ANALYSIS}/projects/{project_a_id}", headers=other_headers).status_code == 404
                assert client.get(f"{ANALYSIS}/projects/{project_a_id}", headers=admin_b).status_code == 404

                # 2. 创建数据源与项目 A 内市场数据集
                ds_resp = client.post(
                    "/api/v1/tenant/data-sources",
                    headers=admin_a,
                    json={
                        "code": "market_p104",
                        "name": "市场报价只读库",
                        "db_kind": "postgresql",
                        "host": biz_host,
                        "port": biz_port,
                        "database_name": biz_db,
                        "schema_name": "public",
                        "username": biz_user,
                        "password": biz_pass,
                        "ssl_mode": "disable",
                        "allowed_tables": ["market_quotes"],
                    },
                )
                assert ds_resp.status_code == 201, ds_resp.text
                source_id = ds_resp.json()["id"]

                created_ds = client.post(
                    f"{ANALYSIS}/datasets",
                    headers=admin_a,
                    json={
                        "name": "门店市场报价表",
                        "project_id": project_a_id,
                        "definition": {
                            "kind": "external",
                            "external": {
                                "source_id": source_id,
                                "table": "market_quotes",
                                "department_id_column": "dept_id",
                                "person_related": False,
                                "columns": {"city": "dimension", "store": "dimension", "price": "measure"},
                            },
                        },
                    },
                )
                assert created_ds.status_code == 200, created_ds.text
                dataset_id = created_ds.json()["id"]

                # 尚未授予策略前：项目 A 内分析师也看不到该数据集（未知范围一律拒绝）
                before_list = client.get(
                    f"{ANALYSIS}/datasets",
                    headers=analyst_headers,
                    params={"project_id": project_a_id},
                )
                assert before_list.status_code == 200
                assert all(item["id"] != dataset_id for item in before_list.json()["items"])

                # 3. 管理员在项目 A 为分析师授予区域范围（city = 华东一城）+ store 脱敏（mask）
                pol_list = client.get(f"{ANALYSIS}/datasets/{dataset_id}/policies", headers=admin_a)
                assert pol_list.status_code == 200
                ds_version = pol_list.json()["version"]

                set_pol = client.put(
                    f"{ANALYSIS}/datasets/{dataset_id}/policies",
                    headers=admin_a,
                    json={
                        "version": ds_version,
                        "policies": [
                            {
                                "project_id": project_a_id,
                                "grantee_type": "employee",
                                "grantee_id": str(analyst_emp_id),
                                "effect": "allow",
                                "row_scope_mode": "business_key",
                                "row_scope_config": {"column": "city", "values": ["华东一城"]},
                                "field_policies": {"city": "plain", "store": "mask", "price": "plain"},
                                "allowed_operations": ["read", "run"],
                                "model_access_level": "summary",
                            }
                        ],
                    },
                )
                assert set_pol.status_code == 200, set_pol.text

                # 跨项目（项目 B）或独立分析（project_id=None）均无法使用项目 A 私有数据集策略
                assert all(
                    item["id"] != dataset_id
                    for item in client.get(f"{ANALYSIS}/datasets", headers=analyst_headers).json()["items"]
                )
                # 项目 B 成员尝试建画布引用项目 A 数据集直接失败 403
                cross_canvas = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=other_headers,
                    json={
                        "name": "跨项目越权画布",
                        "project_id": project_b_id,
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "src",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": dataset_id},
                                }
                            ],
                            "edges": [],
                        },
                    },
                )
                assert cross_canvas.status_code == 403

                # 项目 A 内分析师无 ORG_DEPARTMENT_READ，仍可在项目 A 建画布并执行区域限行查询
                canvas_a = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=analyst_headers,
                    json={
                        "name": "华东区域均价画布",
                        "project_id": project_a_id,
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "src",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": dataset_id},
                                },
                                {
                                    "id": "agg",
                                    "type": "aggregate",
                                    "config_version": 1,
                                    "config": {
                                        "groups": ["city"],
                                        "measures": [
                                            {"op": "count", "column": None, "alias": "cnt"},
                                            {"op": "sum", "column": "price", "alias": "total_price"},
                                            {"op": "avg", "column": "price", "alias": "avg_price"},
                                        ],
                                    },
                                },
                            ],
                            "edges": [
                                {
                                    "id": "e1",
                                    "source": "src",
                                    "source_port": "output",
                                    "target": "agg",
                                    "target_port": "main",
                                    "ordinal": 0,
                                }
                            ],
                        },
                    },
                )
                assert canvas_a.status_code == 200, canvas_a.text
                canvas_a_id = canvas_a.json()["id"]
                canvas_a_ver = canvas_a.json()["version"]

                # 跨项目成员与跨租户管理员都看不到项目 A 画布
                assert client.get(f"{ANALYSIS}/canvases/{canvas_a_id}", headers=other_headers).status_code == 404
                assert client.get(f"{ANALYSIS}/canvases/{canvas_a_id}", headers=admin_b).status_code == 404

                # 运行项目 A 画布：必须仅包含华东一城 3 条（总价 60，均价 20），绝无华南二城（90）
                run_resp = client.post(
                    f"{ANALYSIS}/canvases/{canvas_a_id}/execute",
                    headers=analyst_headers,
                    json={"run_id": str(uuid4()), "version": canvas_a_ver},
                )
                assert run_resp.status_code == 200, run_resp.text
                nodes_by_id = {n["node_id"]: n for n in run_resp.json()["nodes"]}
                assert nodes_by_id["agg"]["rows"] == [
                    {"city": "华东一城", "cnt": 3, "total_price": 60.0, "avg_price": 20.0}
                ]
                # 源节点预览中 store 字段已向量化脱敏，绝不含原名
                src_stores = {row["store"] for row in nodes_by_id["src"]["rows"]}
                assert "甲店旗舰" not in src_stores
                assert "乙店标准" not in src_stores
                assert all("***" in str(val) for val in src_stores)

                # 项目内成员保存草稿（依赖项目私有数据集）必须正常通过
                draft_resp = client.put(
                    f"{ANALYSIS}/draft",
                    headers=analyst_headers,
                    json={
                        "canvas_id": canvas_a_id,
                        "version": canvas_a_ver,
                        "dataset_versions": {dataset_id: ds_version + 1},
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "src",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": dataset_id},
                                }
                            ],
                            "edges": [],
                        },
                    },
                )
                assert draft_resp.status_code == 200, draft_resp.text

                # 4. 字段越权测试：管理员将 price 改为 hide，分析师再运行引用 price 的画布必须失败，目录也不暴露 price
                ds_version = client.get(f"{ANALYSIS}/datasets/{dataset_id}/policies", headers=admin_a).json()["version"]
                # 尝试在业务键限行中引用未声明列必须被 422 拒绝
                bad_col_pol = client.put(
                    f"{ANALYSIS}/datasets/{dataset_id}/policies",
                    headers=admin_a,
                    json={
                        "version": ds_version,
                        "policies": [
                            {
                                "project_id": project_a_id,
                                "grantee_type": "employee",
                                "grantee_id": str(analyst_emp_id),
                                "effect": "allow",
                                "row_scope_mode": "business_key",
                                "row_scope_config": {"column": "undeclared_col", "values": ["x"]},
                                "field_policies": {},
                                "allowed_operations": ["read", "run"],
                                "model_access_level": "schema",
                            }
                        ],
                    },
                )
                assert bad_col_pol.status_code == 422

                hide_pol = client.put(
                    f"{ANALYSIS}/datasets/{dataset_id}/policies",
                    headers=admin_a,
                    json={
                        "version": ds_version,
                        "policies": [
                            {
                                "project_id": project_a_id,
                                "grantee_type": "employee",
                                "grantee_id": str(analyst_emp_id),
                                "effect": "allow",
                                "row_scope_mode": "business_key",
                                "row_scope_config": {"column": "city", "values": ["华东一城"]},
                                "field_policies": {"city": "plain", "store": "mask", "price": "hide"},
                                "allowed_operations": ["read", "run"],
                                "model_access_level": "schema",
                            }
                        ],
                    },
                )
                assert hide_pol.status_code == 200, hide_pol.text
                after_hide_items = client.get(
                    f"{ANALYSIS}/datasets",
                    headers=analyst_headers,
                    params={"project_id": project_a_id},
                ).json()["items"]
                target_ds_item = next(i for i in after_hide_items if i["id"] == dataset_id)
                assert "price" not in target_ds_item["columns"]
                assert target_ds_item["masked_columns"] == ["store"]

                run_after_hide = client.post(
                    f"{ANALYSIS}/canvases/{canvas_a_id}/execute",
                    headers=analyst_headers,
                    json={"run_id": str(uuid4()), "version": canvas_a_ver},
                )
                assert run_after_hide.status_code == 422

                # 5. 将项目角色降为 viewer 后，项目画布可读但不可运行也不可继续编辑原创建画布
                proj_ver = client.get(f"{ANALYSIS}/projects/{project_a_id}", headers=admin_a).json()["version"]
                demote = client.put(
                    f"{ANALYSIS}/projects/{project_a_id}/members",
                    headers=admin_a,
                    json={
                        "version": proj_ver,
                        "members": [{"grantee_type": "employee", "grantee_id": str(analyst_emp_id), "role": "viewer"}],
                    },
                )
                assert demote.status_code == 200
                viewer_run = client.post(
                    f"{ANALYSIS}/canvases/{canvas_a_id}/execute",
                    headers=analyst_headers,
                    json={"run_id": str(uuid4()), "version": canvas_a_ver},
                )
                assert viewer_run.status_code == 403
                viewer_edit = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=analyst_headers,
                    json={
                        "id": canvas_a_id,
                        "version": canvas_a_ver,
                        "name": "降级viewer篡改画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "src",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": dataset_id},
                                }
                            ],
                            "edges": [],
                        },
                    },
                )
                assert viewer_edit.status_code == 403

                # 6. 独立分析路径：管理员授全局整表（all_rows）给另一成员，独立分析可读全部 4 行（150），撤权后立即阻断
                ds_version = client.get(f"{ANALYSIS}/datasets/{dataset_id}/policies", headers=admin_a).json()["version"]
                global_all = client.put(
                    f"{ANALYSIS}/datasets/{dataset_id}/policies",
                    headers=admin_a,
                    json={
                        "version": ds_version,
                        "policies": [
                            {
                                "project_id": None,
                                "grantee_type": "employee",
                                "grantee_id": str(other_emp_id),
                                "effect": "allow",
                                "row_scope_mode": "all_rows",
                                "row_scope_config": {},
                                "field_policies": {},
                                "allowed_operations": ["read", "run"],
                                "model_access_level": "summary",
                            }
                        ],
                    },
                )
                assert global_all.status_code == 200
                standalone_canvas = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=other_headers,
                    json={
                        "name": "独立分析全表画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "src",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": dataset_id},
                                },
                                {
                                    "id": "agg",
                                    "type": "aggregate",
                                    "config_version": 1,
                                    "config": {
                                        "groups": [],
                                        "measures": [
                                            {"op": "count", "column": None, "alias": "cnt"},
                                            {"op": "sum", "column": "price", "alias": "total_price"},
                                        ],
                                    },
                                },
                            ],
                            "edges": [
                                {
                                    "id": "e1",
                                    "source": "src",
                                    "source_port": "output",
                                    "target": "agg",
                                    "target_port": "main",
                                    "ordinal": 0,
                                }
                            ],
                        },
                    },
                )
                assert standalone_canvas.status_code == 200, standalone_canvas.text
                sc_id = standalone_canvas.json()["id"]
                sc_ver = standalone_canvas.json()["version"]
                sc_run = client.post(
                    f"{ANALYSIS}/canvases/{sc_id}/execute",
                    headers=other_headers,
                    json={"run_id": str(uuid4()), "version": sc_ver},
                )
                assert sc_run.status_code == 200, sc_run.text
                sc_nodes = {n["node_id"]: n for n in sc_run.json()["nodes"]}
                assert sc_nodes["agg"]["rows"] == [{"cnt": 4, "total_price": 150.0}]
                # 独立分析列表筛选 standalone_only=true 只返回独立画布
                standalone_list = client.get(
                    f"{ANALYSIS}/canvases",
                    headers=other_headers,
                    params={"standalone_only": "true"},
                )
                assert standalone_list.status_code == 200
                assert [c["id"] for c in standalone_list.json()["items"]] == [sc_id]

                # 清空全部策略后，原独立分析运行立即被拒（不可回退或沿用旧权）
                ds_version = client.get(f"{ANALYSIS}/datasets/{dataset_id}/policies", headers=admin_a).json()["version"]
                revoke_all = client.put(
                    f"{ANALYSIS}/datasets/{dataset_id}/policies",
                    headers=admin_a,
                    json={"version": ds_version, "policies": []},
                )
                assert revoke_all.status_code == 200
                sc_run_revoked = client.post(
                    f"{ANALYSIS}/canvases/{sc_id}/execute",
                    headers=other_headers,
                    json={"run_id": str(uuid4()), "version": sc_ver},
                )
                assert sc_run_revoked.status_code == 403
        finally:
            asyncio.run(cleanup_golden_sample(sample))


@pytest.mark.anyio
async def test_legacy_ab_department_external_dataset_migration_prevents_widening(
    platform_admin_url: str,
) -> None:
    """ADR 0024 §7.2 迁移验收样例：从 ade912340010 升级到 ade912340011，A 部门用户绝不见 B 部门数据，歧义外表被阻断。"""
    ext_db_name = f"ext_mig_ab_{uuid4().hex[:8]}"
    tenant_db_name = f"zghmvp_mig_ab_{uuid4().hex[:8]}"
    tenant_id = uuid4()
    box = SecretBox(TEST_CONFIG_ENCRYPTION_KEY)

    with (
        create_raw_tenant_db(platform_admin_url, db_name=tenant_db_name, migrate=False) as raw_db_name,
        _temporary_external_pg_db(
            platform_admin_url,
            db_name=ext_db_name,
            init_sql=[
                "CREATE TABLE ab_quotes (dept_id TEXT NOT NULL, brand TEXT NOT NULL, price NUMERIC(10, 2) NOT NULL)"
            ],
        ) as (biz_host, biz_port, biz_db, biz_user, biz_pass),
    ):
        tenant_db_url = make_url(platform_admin_url).set(database=raw_db_name).render_as_string(hide_password=False)
        # 1. 先只迁移到升级前版本 ade912340010
        cfg = load_alembic_config(DEFAULT_ALEMBIC_INI, ini_section=TENANT_ALEMBIC_SECTION)
        sync_engine = create_migration_sync_engine(tenant_db_url)
        try:
            with sync_engine.connect() as conn:
                cfg.attributes["connection"] = conn
                command.upgrade(cfg, "ade912340010")
                conn.commit()
        finally:
            sync_engine.dispose()

        root_dept = uuid4()
        dept_a = uuid4()
        dept_b = uuid4()
        deleted_dept = uuid4()
        emp_a_id = uuid4()
        emp_a_account = uuid4()
        src_ok_id = uuid4()
        src_disabled_id = uuid4()
        ds_ab_id = uuid4()
        ds_ambiguous_id = uuid4()

        # 写入外部库 A 部门（2 条合计 30）与 B 部门（1 条 90）数据（管理员写入，只读角色仅查询）
        ext_engine = create_engine(make_url(platform_admin_url).set(database=biz_db), poolclass=NullPool)
        try:
            with ext_engine.begin() as conn:
                conn.exec_driver_sql(
                    "INSERT INTO ab_quotes (dept_id, brand, price) VALUES "
                    f"('{dept_a}', '星辰', 10.0), "
                    f"('{dept_a}', '星辰', 20.0), "
                    f"('{dept_b}', '星辰', 90.0)"
                )
        finally:
            ext_engine.dispose()

        # 2. 在旧版库写入组织、部门闭包、仅授 A 部门读权的员工、正常旧外表与歧义旧外表
        pre_engine = create_engine(tenant_db_url, poolclass=NullPool)
        try:
            with pre_engine.begin() as conn:
                conn.execute(sa.insert(Department).values(id=root_dept, name="总部", sort_order=0, version=1))
                conn.execute(
                    sa.insert(Department).values(
                        [
                            {"id": dept_a, "parent_id": root_dept, "name": "A部门", "sort_order": 1, "version": 1},
                            {"id": dept_b, "parent_id": root_dept, "name": "B部门", "sort_order": 2, "version": 1},
                        ]
                    )
                )
                conn.execute(
                    sa.insert(DepartmentClosure).values(
                        [
                            {"ancestor_id": root_dept, "descendant_id": root_dept, "depth": 0},
                            {"ancestor_id": dept_a, "descendant_id": dept_a, "depth": 0},
                            {"ancestor_id": root_dept, "descendant_id": dept_a, "depth": 1},
                            {"ancestor_id": dept_b, "descendant_id": dept_b, "depth": 0},
                            {"ancestor_id": root_dept, "descendant_id": dept_b, "depth": 1},
                        ]
                    )
                )
                conn.execute(
                    sa.insert(Employee).values(
                        id=emp_a_id,
                        account_id=emp_a_account,
                        employee_no="A001",
                        display_name="A部门分析师",
                        employee_type=EmployeeType.MEMBER.value,
                        primary_department_id=dept_a,
                        version=1,
                    )
                )
                enc_pwd_ok = box.encrypt(
                    biz_pass,
                    aad=build_secret_aad(scope="tenant", key="data_source:ab_ro", tenant_id=tenant_id),
                )
                enc_pwd_disabled = box.encrypt(
                    biz_pass,
                    aad=build_secret_aad(scope="tenant", key="data_source:ab_disabled", tenant_id=tenant_id),
                )
                conn.execute(
                    sa.insert(TenantDataSource).values(
                        [
                            {
                                "id": src_ok_id,
                                "code": "ab_ro",
                                "name": "AB外部库",
                                "db_kind": DataSourceDbKind.POSTGRESQL.value,
                                "host": biz_host,
                                "port": biz_port,
                                "database_name": biz_db,
                                "schema_name": "public",
                                "username": biz_user,
                                "encrypted_password": enc_pwd_ok,
                                "password_last4": biz_pass[-4:],
                                "ssl_mode": DataSourceSslMode.DISABLE.value,
                                "allowed_tables": ["ab_quotes"],
                                "status": DataSourceStatus.ENABLED.value,
                                "created_by_employee_id": emp_a_id,
                                "version": 1,
                            },
                            {
                                "id": src_disabled_id,
                                "code": "ab_disabled",
                                "name": "已停用库",
                                "db_kind": DataSourceDbKind.POSTGRESQL.value,
                                "host": biz_host,
                                "port": biz_port,
                                "database_name": biz_db,
                                "schema_name": "public",
                                "username": biz_user,
                                "encrypted_password": enc_pwd_disabled,
                                "password_last4": biz_pass[-4:],
                                "ssl_mode": DataSourceSslMode.DISABLE.value,
                                "allowed_tables": ["ab_quotes"],
                                "status": DataSourceStatus.DISABLED.value,
                                "created_by_employee_id": emp_a_id,
                                "version": 1,
                            },
                        ]
                    )
                )
                # 用原始 SQL 插入旧版表结构（尚无 project_id / scope_migration_status 列）
                conn.exec_driver_sql(
                    "INSERT INTO analysis_datasets (id, name, owner_employee_id, source_id, definition, version) "
                    "VALUES (%(id)s, %(name)s, %(owner)s, %(src)s, CAST(%(defn)s AS jsonb), 1)",
                    [
                        {
                            "id": ds_ab_id,
                            "name": "AB部门旧外表",
                            "owner": emp_a_id,
                            "src": src_ok_id,
                            "defn": (
                                f'{{"schema_version": 1, "kind": "external", "external": '
                                f'{{"source_id": "{src_ok_id}", "table": "ab_quotes", '
                                f'"department_id_column": "dept_id", "employee_no_column": null, '
                                f'"person_related": false, "columns": {{"brand": "dimension", "price": "measure"}}}}}}'
                            ),
                        },
                        {
                            "id": ds_ambiguous_id,
                            "name": "歧义停用旧外表",
                            "owner": emp_a_id,
                            "src": src_disabled_id,
                            "defn": (
                                f'{{"schema_version": 1, "kind": "external", "external": '
                                f'{{"source_id": "{src_disabled_id}", "table": "ab_quotes", '
                                f'"department_id_column": "dept_id", "employee_no_column": null, '
                                f'"person_related": false, "columns": {{"brand": "dimension", "price": "measure"}}}}}}'
                            ),
                        },
                    ],
                )
                conn.execute(
                    sa.insert(ObjectGrant).values(
                        [
                            {
                                "id": uuid4(),
                                "object_type": ObjectGrantObjectType.ANALYSIS_DATASET,
                                "object_id": ds_ab_id,
                                "grantee_type": ObjectGrantGranteeType.EMPLOYEE.value,
                                "grantee_id": emp_a_id,
                                "include_descendants": False,
                                "access_level": ObjectGrantAccessLevel.READ.value,
                                "granted_by_employee_id": emp_a_id,
                            },
                            {
                                "id": uuid4(),
                                "object_type": ObjectGrantObjectType.ANALYSIS_DATASET,
                                "object_id": ds_ambiguous_id,
                                "grantee_type": ObjectGrantGranteeType.DEPARTMENT.value,
                                "grantee_id": deleted_dept,
                                "include_descendants": False,
                                "access_level": ObjectGrantAccessLevel.READ.value,
                                "granted_by_employee_id": emp_a_id,
                            },
                        ]
                    )
                )
        finally:
            pre_engine.dispose()

        _grant_tenant_role(
            tenant_db_url,
            employee_id=emp_a_id,
            department_id=dept_a,
            permission_codes=[ANALYSIS_DATASET_READ, ORG_DEPARTMENT_READ],
            data_scope_type=TenantDataScopeType.DEPARTMENT,
            seed_catalog=True,
        )

        # 3. 执行真实迁移升级到 head (ade912340011)
        up_engine = create_migration_sync_engine(tenant_db_url)
        try:
            with up_engine.connect() as conn:
                cfg.attributes["connection"] = conn
                command.upgrade(cfg, "head")
                conn.commit()
        finally:
            up_engine.dispose()

        # 4. 核对迁移状态、策略模式与真实范围引擎取数结果（对接 P1-03 compare_permission_baseline）
        async_engine = create_async_engine(_to_async_url(tenant_db_url))
        try:
            sf = async_sessionmaker(async_engine, expire_on_commit=False)
            async with sf() as session:
                ds_ab = await session.get(AnalysisDataset, ds_ab_id)
                ds_amb = await session.get(AnalysisDataset, ds_ambiguous_id)
                assert ds_ab is not None
                assert ds_amb is not None
                assert ds_ab.scope_migration_status == DatasetScopeMigrationStatus.MIGRATED_EQUIVALENT.value
                assert ds_amb.scope_migration_status == DatasetScopeMigrationStatus.PENDING_MANUAL_REVIEW.value

                ab_policies = (
                    await session.scalars(
                        select(AnalysisDatasetPolicy).where(AnalysisDatasetPolicy.dataset_id == ds_ab_id)
                    )
                ).all()
                assert len(ab_policies) == 1
                assert ab_policies[0].row_scope_mode == DatasetRowScopeMode.DEPARTMENT_DOMAIN.value
                assert (
                    await session.scalars(
                        select(AnalysisDatasetPolicy).where(AnalysisDatasetPolicy.dataset_id == ds_ambiguous_id)
                    )
                ).all() == []

                plan_perms = frozenset({ANALYSIS_DATASET_READ, ORG_DEPARTMENT_READ})
                grants = await load_tenant_grants(
                    session,
                    tenant_id=tenant_id,
                    employee_id=emp_a_id,
                    plan_permissions=plan_perms,
                )
                ctx = TenantContext(
                    tenant_id=tenant_id,
                    tenant_code="mig_ab",
                    tenant_name="迁移测试租户",
                    account_id=emp_a_account,
                    employee_id=emp_a_id,
                    session_id=None,
                    session_version=1,
                    plan_permissions=plan_perms,
                    request_id="req-mig-ab",
                    grants=grants,
                )

                # 歧义外表必须阻断读取，严禁降级为整表可读
                amb_access = await evaluate_dataset_access(
                    session, ctx=ctx, dataset=ds_amb, required_operation="run", all_columns=("brand", "price")
                )
                assert amb_access.allowed is False
                assert amb_access.denied_reason == "pending_manual_review"

                # 正常旧外表经等效迁移后，用真实数据范围引擎取数：A 部门用户绝不见 B 部门数据
                ab_access = await evaluate_dataset_access(
                    session, ctx=ctx, dataset=ds_ab, required_operation="run", all_columns=("brand", "price")
                )
                assert ab_access.allowed is True
                assert ab_access.requires_department_domain is True

                parsed_def = DatasetDefinition.model_validate(ds_ab.definition)
                assert parsed_def.external is not None
                settings = _make_settings(platform_admin_url, secrets.token_hex(32), TEST_CONFIG_ENCRYPTION_KEY)
                frame, allowed_depts = await external_view(
                    ctx,
                    session,
                    parsed_def.external,
                    box,
                    settings,
                    policy_access=ab_access,
                    dataset_id=ds_ab.id,
                )
                assert allowed_depts == frozenset({str(dept_a)})
                assert frame.height == 2
                total_val = float(frame["price"].sum())  # type: ignore[arg-type]
                assert total_val == pytest.approx(30.0)

                # 与升级前基线预期逐项比对，确认零放宽、零丢数、零漂移
                baseline_before = [
                    PermissionBaselineExpectation(
                        actor_id=str(emp_a_id),
                        dataset_id=str(ds_ab_id),
                        allowed_department_ids=frozenset({str(dept_a)}),
                        visible_row_count=2,
                        total_measure_value=30.0,
                    )
                ]
                baseline_after = [
                    PermissionBaselineExpectation(
                        actor_id=str(emp_a_id),
                        dataset_id=str(ds_ab_id),
                        allowed_department_ids=allowed_depts,
                        visible_row_count=frame.height,
                        total_measure_value=total_val,
                    )
                ]
                cmp_report = compare_permission_baseline(baseline_before, baseline_after)
                assert cmp_report.passed is True, f"迁移防放宽校验失败: {cmp_report.regressions}"
        finally:
            await async_engine.dispose()


def test_external_policy_requires_data_source_manage_builtin_policy_and_emp_only_schema(
    platform_admin_url: str,
) -> None:
    """回归覆盖 PR #322 四项阻塞修复：外表策略须持 data_source:manage、内建表执行行列裁剪及仅工号结构推导。"""
    ext_db_name = f"ext_p104_r2_{uuid4().hex[:8]}"
    with (
        temporary_platform_database(platform_admin_url) as (_, url),
        _temporary_external_pg_db(
            platform_admin_url,
            db_name=ext_db_name,
            init_sql=["CREATE TABLE staff_sales (emp_no TEXT NOT NULL, amount NUMERIC(10, 2) NOT NULL)"],
        ) as (biz_host, biz_port, biz_db, biz_user, biz_pass),
    ):
        sample = asyncio.run(build_golden_sample(url))
        tenant_a = sample.tenants["A"]
        tenant_a_db_url = make_url(url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
        settings = _make_settings(url, secrets.token_hex(32), generate_encryption_key())

        ext_engine = create_engine(make_url(platform_admin_url).set(database=biz_db), poolclass=NullPool)
        try:
            with ext_engine.begin() as conn:
                conn.exec_driver_sql("INSERT INTO staff_sales (emp_no, amount) VALUES ('R1', 100.0), ('R2', 200.0)")
        finally:
            ext_engine.dispose()

        # 王芳拥有 analysis:dataset:manage 但没有 data_source:manage，绝不可读写外表策略
        wf_acc = sample.accounts["王芳"]
        wf_emp_id = wf_acc.employee_ids_by_tenant["A"]
        _grant_tenant_role(
            tenant_a_db_url,
            employee_id=wf_emp_id,
            department_id=tenant_a.departments["east"],
            permission_codes=[
                ANALYSIS_DATASET_READ,
                ANALYSIS_DATASET_MANAGE,
                ANALYSIS_CANVAS_READ,
                ANALYSIS_CANVAS_MANAGE,
                ANALYSIS_CANVAS_EXECUTE,
                ORG_DEPARTMENT_READ,
            ],
        )

        # 获取租户 A 管理员员工 ID
        t_engine = create_engine(tenant_a_db_url, poolclass=NullPool)
        try:
            with t_engine.connect() as conn:
                admin_emp_id = conn.execute(
                    sa.select(Employee.id).where(Employee.account_id == tenant_a.initial_admin_account_id)
                ).scalar_one()
        finally:
            t_engine.dispose()

        app = create_app(settings=settings)
        try:
            with TestClient(app, base_url="https://testserver") as client:
                admin_a = _auth(
                    _login_tenant(client, username=tenant_a.initial_admin_username, tenant_id=tenant_a.tenant_id)
                )
                wf_headers = _auth(_login_tenant(client, username=wf_acc.username, tenant_id=tenant_a.tenant_id))

                # 1. 创建仅绑定工号列的涉人外部表（department_id_column=None）
                ds_resp = client.post(
                    "/api/v1/tenant/data-sources",
                    headers=admin_a,
                    json={
                        "code": "staff_p104",
                        "name": "员工业绩只读库",
                        "db_kind": "postgresql",
                        "host": biz_host,
                        "port": biz_port,
                        "database_name": biz_db,
                        "schema_name": "public",
                        "username": biz_user,
                        "password": biz_pass,
                        "ssl_mode": "disable",
                        "allowed_tables": ["staff_sales"],
                    },
                )
                assert ds_resp.status_code == 201, ds_resp.text
                source_id = ds_resp.json()["id"]

                emp_ds = client.post(
                    f"{ANALYSIS}/datasets",
                    headers=admin_a,
                    json={
                        "name": "涉人工号业绩表",
                        "definition": {
                            "kind": "external",
                            "external": {
                                "source_id": source_id,
                                "table": "staff_sales",
                                "employee_no_column": "emp_no",
                                "person_related": True,
                                "columns": {"amount": "measure"},
                            },
                        },
                    },
                )
                assert emp_ds.status_code == 200, emp_ds.text
                emp_ds_id = emp_ds.json()["id"]

                # 阻塞 1：缺少 data_source:manage 访问或修改外部表策略一律返回 403
                assert client.get(f"{ANALYSIS}/datasets/{emp_ds_id}/policies", headers=wf_headers).status_code == 403
                assert (
                    client.put(
                        f"{ANALYSIS}/datasets/{emp_ds_id}/policies",
                        headers=wf_headers,
                        json={
                            "version": 1,
                            "policies": [
                                {
                                    "project_id": None,
                                    "grantee_type": "employee",
                                    "grantee_id": str(wf_emp_id),
                                    "effect": "allow",
                                    "row_scope_mode": "department_domain",
                                    "row_scope_config": {},
                                    "field_policies": {},
                                    "allowed_operations": ["read", "run"],
                                    "model_access_level": "schema",
                                }
                            ],
                        },
                    ).status_code
                    == 403
                )

                # 阻塞 4：仅工号涉人外表纳入五级策略后，保存画布与结构推导必须返回 200（绝不抛 500）
                pol_ver = client.get(f"{ANALYSIS}/datasets/{emp_ds_id}/policies", headers=admin_a).json()["version"]
                set_emp_pol = client.put(
                    f"{ANALYSIS}/datasets/{emp_ds_id}/policies",
                    headers=admin_a,
                    json={
                        "version": pol_ver,
                        "policies": [
                            {
                                "project_id": None,
                                "grantee_type": "employee",
                                "grantee_id": str(admin_emp_id),
                                "effect": "allow",
                                "row_scope_mode": "department_domain",
                                "row_scope_config": {},
                                "field_policies": {},
                                "allowed_operations": ["read", "run"],
                                "model_access_level": "schema",
                            }
                        ],
                    },
                )
                assert set_emp_pol.status_code == 200, set_emp_pol.text

                emp_canvas = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=admin_a,
                    json={
                        "name": "涉人仅工号结构推导画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "src",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": emp_ds_id},
                                },
                                {
                                    "id": "agg",
                                    "type": "aggregate",
                                    "config_version": 1,
                                    "config": {
                                        "groups": ["department_name"],
                                        "measures": [{"op": "distinct_person", "column": None, "alias": "people"}],
                                    },
                                },
                            ],
                            "edges": [
                                {
                                    "id": "e1",
                                    "source": "src",
                                    "source_port": "output",
                                    "target": "agg",
                                    "target_port": "main",
                                    "ordinal": 0,
                                }
                            ],
                        },
                    },
                )
                assert emp_canvas.status_code == 200, emp_canvas.text
                schema_resp = client.post(
                    f"{ANALYSIS}/canvases/{emp_canvas.json()['id']}/schema",
                    headers=admin_a,
                    json={"version": emp_canvas.json()["version"]},
                )
                assert schema_resp.status_code == 200, schema_resp.text

                # 阻塞 2 & 3：内建部门表应用部门域拒绝（排除财务部）+ name 脱敏，再改 hide 后彻底屏蔽
                dept_ds = client.post(
                    f"{ANALYSIS}/datasets",
                    headers=admin_a,
                    json={"name": "内建部门视图", "definition": {"kind": "departments"}},
                )
                assert dept_ds.status_code == 200, dept_ds.text
                dept_ds_id = dept_ds.json()["id"]
                finance_id = str(tenant_a.departments["finance"])

                dept_pol_ver = client.get(f"{ANALYSIS}/datasets/{dept_ds_id}/policies", headers=admin_a).json()[
                    "version"
                ]
                set_dept_pol = client.put(
                    f"{ANALYSIS}/datasets/{dept_ds_id}/policies",
                    headers=admin_a,
                    json={
                        "version": dept_pol_ver,
                        "policies": [
                            {
                                "project_id": None,
                                "grantee_type": "employee",
                                "grantee_id": str(admin_emp_id),
                                "effect": "allow",
                                "row_scope_mode": "department_domain",
                                "row_scope_config": {},
                                "field_policies": {"name": "mask"},
                                "allowed_operations": ["read", "run"],
                                "model_access_level": "schema",
                            },
                            {
                                "project_id": None,
                                "grantee_type": "employee",
                                "grantee_id": str(admin_emp_id),
                                "effect": "deny",
                                "row_scope_mode": "department_domain",
                                "row_scope_config": {"department_ids": [finance_id]},
                                "field_policies": {},
                                "allowed_operations": [],
                                "model_access_level": "detail",
                            },
                        ],
                    },
                )
                assert set_dept_pol.status_code == 200, set_dept_pol.text

                dept_canvas = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=admin_a,
                    json={
                        "name": "内建部门策略画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "src",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": dept_ds_id},
                                }
                            ],
                            "edges": [],
                        },
                    },
                )
                assert dept_canvas.status_code == 200, dept_canvas.text
                dc_id = dept_canvas.json()["id"]
                dc_ver = dept_canvas.json()["version"]

                dc_run = client.post(
                    f"{ANALYSIS}/canvases/{dc_id}/execute",
                    headers=admin_a,
                    json={"run_id": str(uuid4()), "version": dc_ver},
                )
                assert dc_run.status_code == 200, dc_run.text
                rows = dc_run.json()["nodes"][0]["rows"]
                # 租户 A 原有 5 个部门（根、华东大区、财务部、销售一部、销售二部），排除财务部后剩 4 个，且全部脱敏
                assert len(rows) == 4
                assert all("***" in str(r["name"]) for r in rows)
                assert all("财务部" not in str(r["name"]) for r in rows)

                # 将内建部门表 name 改为 hide：目录不暴露且运行被 403 拒绝
                dept_pol_ver = client.get(f"{ANALYSIS}/datasets/{dept_ds_id}/policies", headers=admin_a).json()[
                    "version"
                ]
                hide_dept = client.put(
                    f"{ANALYSIS}/datasets/{dept_ds_id}/policies",
                    headers=admin_a,
                    json={
                        "version": dept_pol_ver,
                        "policies": [
                            {
                                "project_id": None,
                                "grantee_type": "employee",
                                "grantee_id": str(admin_emp_id),
                                "effect": "allow",
                                "row_scope_mode": "department_domain",
                                "row_scope_config": {},
                                "field_policies": {"name": "hide"},
                                "allowed_operations": ["read", "run"],
                                "model_access_level": "schema",
                            }
                        ],
                    },
                )
                assert hide_dept.status_code == 200, hide_dept.text
                ds_items = client.get(f"{ANALYSIS}/datasets", headers=admin_a).json()["items"]
                assert all(item["id"] != dept_ds_id for item in ds_items)
                assert (
                    client.post(
                        f"{ANALYSIS}/canvases/{dc_id}/execute",
                        headers=admin_a,
                        json={"run_id": str(uuid4()), "version": dc_ver},
                    ).status_code
                    == 403
                )
        finally:
            asyncio.run(cleanup_golden_sample(sample))


def test_project_scoped_draft_validation_save_preview_and_revocation(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """新项目画布草稿（canvas_id=None, project_id=P）支持项目专属授权数据集校验/保存/预览，并阻断非成员与撤员后读取。"""
    with temporary_platform_database(platform_admin_url) as (_, url):
        sample = asyncio.run(build_golden_sample(url))
        tenant_a = sample.tenants["A"]
        tenant_a_db_url = make_url(url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
        settings = _make_settings(url, secrets.token_hex(32), TEST_CONFIG_ENCRYPTION_KEY).model_copy(
            update={"file_storage_root": tmp_path}
        )

        owner_acc = sample.accounts["李华"]
        owner_emp = owner_acc.employee_ids_by_tenant["A"]
        analyst_acc = sample.accounts["赵磊"]
        analyst_emp = analyst_acc.employee_ids_by_tenant["A"]
        outsider_acc = sample.accounts["张明"]
        outsider_emp = outsider_acc.employee_ids_by_tenant["A"]

        _grant_tenant_role(
            tenant_a_db_url,
            employee_id=owner_emp,
            department_id=tenant_a.departments["sales_1"],
            permission_codes=[
                ANALYSIS_DATASET_READ,
                ANALYSIS_DATASET_MANAGE,
                ANALYSIS_CANVAS_READ,
                ANALYSIS_CANVAS_MANAGE,
                ANALYSIS_CANVAS_EXECUTE,
            ],
            data_scope_type=TenantDataScopeType.ALL,
        )
        for emp_id, dept_key in ((analyst_emp, "sales_2"), (outsider_emp, "sales_1")):
            _grant_tenant_role(
                tenant_a_db_url,
                employee_id=emp_id,
                department_id=tenant_a.departments[dept_key],
                permission_codes=[
                    ANALYSIS_DATASET_READ,
                    ANALYSIS_CANVAS_READ,
                    ANALYSIS_CANVAS_MANAGE,
                    ANALYSIS_CANVAS_EXECUTE,
                ],
                data_scope_type=TenantDataScopeType.DEPARTMENT,
            )

        try:
            with TestClient(create_app(settings=settings)) as client:
                h_owner = _auth(_login_tenant(client, username=owner_acc.username, tenant_id=tenant_a.tenant_id))
                h_analyst = _auth(_login_tenant(client, username=analyst_acc.username, tenant_id=tenant_a.tenant_id))
                h_outsider = _auth(_login_tenant(client, username=outsider_acc.username, tenant_id=tenant_a.tenant_id))

                proj_res = client.post(
                    f"{ANALYSIS}/projects",
                    headers=h_owner,
                    json={"name": "草稿项目范围测试"},
                )
                assert proj_res.status_code == 200, proj_res.text
                proj_id = proj_res.json()["id"]
                proj_ver = proj_res.json()["version"]

                mem_res = client.put(
                    f"{ANALYSIS}/projects/{proj_id}/members",
                    headers=h_owner,
                    json={
                        "version": proj_ver,
                        "members": [
                            {"grantee_type": "employee", "grantee_id": str(owner_emp), "role": "owner"},
                            {"grantee_type": "employee", "grantee_id": str(analyst_emp), "role": "analyst"},
                        ],
                    },
                )
                assert mem_res.status_code == 200, mem_res.text
                proj_ver = mem_res.json()["version"]

                csv_b64 = base64.b64encode("city,price\n华东一城,120\n华北二城,999\n".encode()).decode()
                ds_res = client.post(
                    f"{ANALYSIS}/datasets/file",
                    headers=h_owner,
                    json={
                        "name": "项目专属价格表",
                        "project_id": proj_id,
                        "original_filename": "p.csv",
                        "batch_label": "首批",
                        "xlsx": csv_b64,
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": [
                            {"index": 1, "name": "city", "kind": "dimension"},
                            {"index": 2, "name": "price", "kind": "measure"},
                        ],
                    },
                )
                assert ds_res.status_code == 200, ds_res.text
                ds_id = ds_res.json()["id"]

                pol_ver = client.get(f"{ANALYSIS}/datasets/{ds_id}/policies", headers=h_owner).json()["version"]
                pol_res = client.put(
                    f"{ANALYSIS}/datasets/{ds_id}/policies",
                    headers=h_owner,
                    json={
                        "version": pol_ver,
                        "policies": [
                            {
                                "project_id": proj_id,
                                "grantee_type": "employee",
                                "grantee_id": str(analyst_emp),
                                "effect": "allow",
                                "row_scope_mode": "business_key",
                                "row_scope_config": {"column": "city", "values": ["华东一城"]},
                                "field_policies": {},
                                "allowed_operations": ["read", "run"],
                                "model_access_level": "none",
                            }
                        ],
                    },
                )
                assert pol_res.status_code == 200, pol_res.text
                ds_ver = client.get(f"{ANALYSIS}/datasets/{ds_id}/policies", headers=h_owner).json()["version"]

                draft_def = {
                    "schema_version": 2,
                    "nodes": [{"id": "s1", "type": "dataset", "config_version": 1, "config": {"dataset_id": ds_id}}],
                    "edges": [],
                }
                base_payload = {
                    "dataset_versions": {ds_id: ds_ver},
                    "definition": draft_def,
                    "parameters": [],
                }

                # 不带 project_id 无法访问仅限项目内授权的数据集
                assert (
                    client.post(f"{ANALYSIS}/draft/validate", headers=h_analyst, json=base_payload).status_code == 403
                )
                assert client.put(f"{ANALYSIS}/draft", headers=h_analyst, json=base_payload).status_code == 403

                # 携带 project_id=P：分析师可校验、保存、读取并预览（仅返回华东一城 1 行）
                proj_payload = {**base_payload, "project_id": proj_id}
                val_ok = client.post(f"{ANALYSIS}/draft/validate", headers=h_analyst, json=proj_payload)
                assert val_ok.status_code == 200, val_ok.text
                assert val_ok.json()["issues"] == []

                save_ok = client.put(f"{ANALYSIS}/draft", headers=h_analyst, json=proj_payload)
                assert save_ok.status_code == 200, save_ok.text
                assert save_ok.json()["draft"]["project_id"] == proj_id

                # 独立新建槽（未指定 project_id）与项目槽严格隔离
                get_standalone = client.get(f"{ANALYSIS}/draft", headers=h_analyst)
                assert get_standalone.status_code == 200, get_standalone.text
                assert get_standalone.json()["draft"] is None

                get_ok = client.get(f"{ANALYSIS}/draft?project_id={proj_id}", headers=h_analyst)
                assert get_ok.status_code == 200, get_ok.text
                assert get_ok.json()["unavailable"] is False
                assert get_ok.json()["draft"]["project_id"] == proj_id

                prev_ok = client.post(
                    f"{ANALYSIS}/draft/preview",
                    headers=h_analyst,
                    json={**proj_payload, "node_id": "s1", "port": "output"},
                )
                assert prev_ok.status_code == 200, prev_ok.text
                assert prev_ok.json()["nodes"][0]["rows"] == [{"city": "华东一城", "price": 120}]

                # 非项目成员传 project_id=P 返回 404 防枚举
                assert (
                    client.post(f"{ANALYSIS}/draft/validate", headers=h_outsider, json=proj_payload).status_code == 404
                )
                assert client.put(f"{ANALYSIS}/draft", headers=h_outsider, json=proj_payload).status_code == 404

                # 降级为 viewer 不允许在项目中保存草稿（403）
                demote = client.put(
                    f"{ANALYSIS}/projects/{proj_id}/members",
                    headers=h_owner,
                    json={
                        "version": proj_ver,
                        "members": [
                            {"grantee_type": "employee", "grantee_id": str(owner_emp), "role": "owner"},
                            {"grantee_type": "employee", "grantee_id": str(analyst_emp), "role": "viewer"},
                        ],
                    },
                )
                assert demote.status_code == 200, demote.text
                proj_ver = demote.json()["version"]
                assert client.put(f"{ANALYSIS}/draft", headers=h_analyst, json=proj_payload).status_code == 403
                assert (
                    client.get(f"{ANALYSIS}/draft?project_id={proj_id}", headers=h_analyst).json()["unavailable"]
                    is True
                )

                # 撤出项目成员后：校验返回 404、读取草稿标记不可用
                remove = client.put(
                    f"{ANALYSIS}/projects/{proj_id}/members",
                    headers=h_owner,
                    json={
                        "version": proj_ver,
                        "members": [{"grantee_type": "employee", "grantee_id": str(owner_emp), "role": "owner"}],
                    },
                )
                assert remove.status_code == 200, remove.text
                assert (
                    client.post(f"{ANALYSIS}/draft/validate", headers=h_analyst, json=proj_payload).status_code == 404
                )
                assert (
                    client.get(f"{ANALYSIS}/draft?project_id={proj_id}", headers=h_analyst).json()["unavailable"]
                    is True
                )
        finally:
            asyncio.run(cleanup_golden_sample(sample))
