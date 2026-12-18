"""第一阶段整体验收 7 项后端阻塞问题（#307 Astra 验收整改）单元与真实 PG18 端到端回归测试。

覆盖范围：
- Blocker 1：个人/部门、全局/项目交叠授权严禁跨行范围拉宽字段、操作（combine/code/export）或模型档位；
- Blocker 2：导出取数、计算、证据与下载二次复核统一采用 run ∩ export 精确交集；
- Blocker 3：项目数据集在锁内强制重验项目成员写权、归档状态与 edit 策略（覆盖撤员、降级、归档与旧协作者）；
- Blocker 4：数据集 code 操作许可在预览、运行、导出、复核与引擎层全链路生效（含分流、改名、组合后接 SQL/Python）；
- Blocker 5：模型档位子集存在缺口（如 schema,detail 省略 summary）时主备模型均 0 次调用；
- Blocker 6：零目录差异租户走真实 migrate_tenant 升级（无演练手动 bump）自动推进版本、失效旧凭据并淘汰缓存；
- Blocker 7：多源多分支画布导出单分支或关联前节点不抛 KeyError，证据与二人复核严格限定目标子图。
"""

import asyncio
import base64
import secrets
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import polars as pl
import psycopg
import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from psycopg import sql as pg_sql
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.ai.analysis import Facts
from app.auth.analysis_access import (
    access_covers_baseline,
    apply_dataset_row_and_field_policy,
    evaluate_policies_in_memory,
    intersect_dataset_access,
)
from app.auth.authorization import GrantsCache, TenantContext, load_tenant_grants
from app.auth.catalog_sync import sync_permission_catalog
from app.auth.field_policy import FieldPolicyLevel
from app.auth.permissions import (
    ANALYSIS_CANVAS_EXECUTE,
    ANALYSIS_CANVAS_MANAGE,
    ANALYSIS_CANVAS_READ,
    ANALYSIS_DATASET_MANAGE,
    ANALYSIS_DATASET_READ,
    ANALYSIS_PYTHON_AUTHOR,
    PermissionScope,
    list_permission_codes,
)
from app.auth.policy_version import AUTH_POLICY_CHANNEL, PolicyChangePublisher, read_policy_version
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import SecretBox, generate_encryption_key
from app.db.platform.accounts import PlatformAccount, PlatformAccountStatus
from app.db.platform.plans import Plan, PlanStatus
from app.db.platform.tenants import Tenant, TenantLifecycleStatus, TenantMigrationStatus
from app.db.tenant.analysis import (
    AnalysisDataset,
    AnalysisDatasetPolicy,
    AnalysisFileBatch,
    AnalysisFileBatchStatus,
    DatasetModelAccessLevel,
    DatasetPolicyEffect,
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
from app.engine.analytics.combine import combine as engine_combine
from app.engine.analytics.nodes import JoinNode
from app.engine.analytics.plan import State as EngineState
from app.engine.analytics.sandbox import ROW_DEPARTMENT, Limits, View
from app.main import create_app
from app.modules.analysis.evidence import Receipt, binding, open_evidence
from app.modules.analysis.model_access import (
    ModelAccessCandidate,
    SourceAccessInput,
    select_qualified_model_candidate,
)
from app.tenancy.database import create_tenant_database, drop_tenant_database
from app.tenancy.migration_engine import create_migration_sync_engine
from app.tenancy.migrator import TenantMigrationOutcome, migrate_tenant
from app.tenancy.schema_version import DEFAULT_ALEMBIC_INI, TENANT_ALEMBIC_SECTION
from tests.api.test_analysis_chat import ANALYSIS
from tests.api.test_analysis_projects_and_policies_api import _grant_tenant_role
from tests.api.test_data_sources import _auth, _login_tenant, _make_settings
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import build_golden_sample, cleanup_golden_sample


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def _make_policy(
    *,
    dataset_id: UUID,
    grantee_type: ObjectGrantGranteeType,
    grantee_id: UUID,
    effect: DatasetPolicyEffect = DatasetPolicyEffect.ALLOW,
    project_id: UUID | None = None,
    row_scope_mode: DatasetRowScopeMode = DatasetRowScopeMode.ALL_ROWS,
    row_scope_config: dict[str, object] | None = None,
    field_policies: dict[str, str] | None = None,
    allowed_operations: list[str] | None = None,
    model_access_level: DatasetModelAccessLevel = DatasetModelAccessLevel.NONE,
) -> AnalysisDatasetPolicy:
    return AnalysisDatasetPolicy(
        id=uuid4(),
        dataset_id=dataset_id,
        project_id=project_id,
        grantee_type=grantee_type.value,
        grantee_id=grantee_id,
        include_descendants=False,
        effect=effect.value,
        row_scope_mode=row_scope_mode.value,
        row_scope_config=row_scope_config or {},
        field_policies=field_policies or {},
        allowed_operations=allowed_operations or ["read", "run"],
        model_access_level=model_access_level.value,
        granted_by_employee_id=grantee_id,
    )


def test_blocker1_overlapping_grants_no_cross_scope_widening_unit() -> None:
    """Blocker 1 单元复现：个人+部门、全局+项目交叠授权严禁把 A 区明文/组合/模型档位扩到 B 区。"""
    ds_id = uuid4()
    emp_id = uuid4()
    dept_id = uuid4()
    proj_id = uuid4()

    # 1. 部门授权仅可读跑 B 区、隐藏 price、模型 none；个人授权 A 区明文、可组合/代码/导出、模型 detail
    p_dept_b = _make_policy(
        dataset_id=ds_id,
        grantee_type=ObjectGrantGranteeType.DEPARTMENT,
        grantee_id=dept_id,
        row_scope_mode=DatasetRowScopeMode.BUSINESS_KEY,
        row_scope_config={"column": "city", "values": ["B"]},
        field_policies={"price": "hide"},
        allowed_operations=["read", "run"],
        model_access_level=DatasetModelAccessLevel.NONE,
    )
    p_emp_a = _make_policy(
        dataset_id=ds_id,
        grantee_type=ObjectGrantGranteeType.EMPLOYEE,
        grantee_id=emp_id,
        row_scope_mode=DatasetRowScopeMode.BUSINESS_KEY,
        row_scope_config={"column": "city", "values": ["A"]},
        field_policies={},
        allowed_operations=["read", "run", "combine", "code", "export"],
        model_access_level=DatasetModelAccessLevel.DETAIL,
    )

    run_access = evaluate_policies_in_memory(
        dataset_project_id=None,
        scope_migration_status=DatasetScopeMigrationStatus.MIGRATED_EQUIVALENT.value,
        policies=[p_dept_b, p_emp_a],
        employee_id=emp_id,
        direct_depts={dept_id},
        ancestor_depts={dept_id},
        target_project_id=None,
        required_operation="run",
        all_columns=("city", "price"),
    )
    assert run_access.allowed is True
    assert "combine" not in run_access.allowed_operations
    assert "code" not in run_access.allowed_operations
    assert "export" not in run_access.allowed_operations
    assert run_access.model_access_level is DatasetModelAccessLevel.NONE
    assert run_access.partially_hidden_columns == frozenset({"price"})

    raw = pl.DataFrame({"city": ["A", "B", "C"], "price": [10.0, 90.0, 500.0]})
    trimmed = apply_dataset_row_and_field_policy(raw, run_access)
    rows = {r["city"]: r["price"] for r in trimmed.to_dicts()}
    assert rows == {"A": 10.0, "B": None}

    # 导出交集仅剩 A 区，B 区绝不混入
    export_access = evaluate_policies_in_memory(
        dataset_project_id=None,
        scope_migration_status=DatasetScopeMigrationStatus.MIGRATED_EQUIVALENT.value,
        policies=[p_dept_b, p_emp_a],
        employee_id=emp_id,
        direct_depts={dept_id},
        ancestor_depts={dept_id},
        target_project_id=None,
        required_operation="export",
        all_columns=("city", "price"),
    )
    inter = intersect_dataset_access(run_access, export_access, satisfied_operations=frozenset({"run", "export"}))
    assert inter.allowed is True
    exported = apply_dataset_row_and_field_policy(raw, inter)
    assert exported.to_dicts() == [{"city": "A", "price": 10.0}]

    # 2. 全局策略（B 区 price=mask、仅 read/run、model=schema）+ 项目策略（A 区明文、可 combine、model=detail）
    p_global_b = _make_policy(
        dataset_id=ds_id,
        project_id=None,
        grantee_type=ObjectGrantGranteeType.DEPARTMENT,
        grantee_id=dept_id,
        row_scope_mode=DatasetRowScopeMode.BUSINESS_KEY,
        row_scope_config={"column": "city", "values": ["B"]},
        field_policies={"price": "mask"},
        allowed_operations=["read", "run"],
        model_access_level=DatasetModelAccessLevel.SCHEMA,
    )
    p_proj_a = _make_policy(
        dataset_id=ds_id,
        project_id=proj_id,
        grantee_type=ObjectGrantGranteeType.EMPLOYEE,
        grantee_id=emp_id,
        row_scope_mode=DatasetRowScopeMode.BUSINESS_KEY,
        row_scope_config={"column": "city", "values": ["A"]},
        field_policies={},
        allowed_operations=["read", "run", "combine"],
        model_access_level=DatasetModelAccessLevel.DETAIL,
    )
    proj_run = evaluate_policies_in_memory(
        dataset_project_id=proj_id,
        scope_migration_status=DatasetScopeMigrationStatus.MIGRATED_EQUIVALENT.value,
        policies=[p_global_b, p_proj_a],
        employee_id=emp_id,
        direct_depts={dept_id},
        ancestor_depts={dept_id},
        target_project_id=proj_id,
        required_operation="run",
        all_columns=("city", "price"),
    )
    assert proj_run.allowed is True
    assert "combine" not in proj_run.allowed_operations
    assert proj_run.model_access_level is DatasetModelAccessLevel.SCHEMA
    assert proj_run.field_levels["price"] is FieldPolicyLevel.MASK
    proj_trimmed = apply_dataset_row_and_field_policy(raw, proj_run)
    proj_rows = {r["city"]: r["price"] for r in proj_trimmed.to_dicts()}
    assert proj_rows["A"] == "10.0"
    assert proj_rows["B"] != "90.0"
    assert "*" in str(proj_rows["B"])


def test_blocker5_model_access_subset_gap_blocks_primary_and_backup_zero_calls() -> None:
    """Blocker 5 单元回归：租户档位子集 schema,detail 移除 summary 后，主备均拒绝 summary_qa 且不误放行。"""
    primary = ModelAccessCandidate(
        model_id=uuid4(),
        model_name="primary-detail",
        provider_code="dashscope_cn",
        tenant_authorized=True,
        tenant_max_level=DatasetModelAccessLevel.DETAIL,
        is_backup=False,
    )
    backup = ModelAccessCandidate(
        model_id=uuid4(),
        model_name="backup-detail",
        provider_code="openai",
        tenant_authorized=True,
        tenant_max_level=DatasetModelAccessLevel.DETAIL,
        is_backup=True,
    )
    src = SourceAccessInput(
        source_id="ds1",
        source_kind="external",
        policy_model_access_level=DatasetModelAccessLevel.DETAIL,
    )
    gap_levels = (DatasetModelAccessLevel.SCHEMA, DatasetModelAccessLevel.DETAIL)

    selected_sum, dec_sum = select_qualified_model_candidate(
        (primary, backup),
        sources=(src,),
        purpose="summary_qa",
        tenant_allowed_levels=gap_levels,
    )
    assert selected_sum is None
    assert dec_sum.allowed is False
    assert dec_sum.effective_level is DatasetModelAccessLevel.NONE
    assert dec_sum.denied_reason == "fallback_tenant_tier_not_allowed"

    # schema 在集合内，结构提案仍正常放行主模型
    selected_schema, dec_schema = select_qualified_model_candidate(
        (primary, backup),
        sources=(src,),
        purpose="structure_proposal",
        tenant_allowed_levels=gap_levels,
    )
    assert selected_schema == primary
    assert dec_schema.allowed is True
    assert dec_schema.effective_level is DatasetModelAccessLevel.SCHEMA


def test_blockers_1_2_4_7_overlapping_export_scope_code_permission_and_multibranch_subgraph(
    platform_admin_url: str,
) -> None:
    """真实 PG18 端到端回归：
    - Blocker 1：交叠授权运行不泄露隐藏区数值、禁止非法组合；
    - Blocker 2：导出取数与证据统一按 run ∩ export 交集，run 单独收窄后原导出下载 403；
    - Blocker 4：缺少 code 操作权限或显式拒绝 code 时（含分流/改名/组合上游）拒绝 SQL/Python 预览、运行、导出与复核；
    - Blocker 7：多源画布独立分支与关联前节点导出不抛 KeyError，且第二位授权充分分析师可复核一致。
    """
    with temporary_platform_database(platform_admin_url) as (_, url):
        sample = asyncio.run(build_golden_sample(url))
        tenant_a = sample.tenants["A"]
        tenant_a_db_url = make_url(url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
        settings = _make_settings(url, secrets.token_hex(32), generate_encryption_key())

        mgr_acc = sample.accounts["李华"]
        mgr_emp_id = mgr_acc.employee_ids_by_tenant["A"]
        analyst_acc = sample.accounts["赵磊"]
        analyst_emp_id = analyst_acc.employee_ids_by_tenant["A"]
        peer_acc = sample.accounts["王芳"]
        peer_emp_id = peer_acc.employee_ids_by_tenant["A"]

        dept_s1 = tenant_a.departments["sales_1"]
        # 确认赵磊所属部门
        eng0 = create_engine(tenant_a_db_url, poolclass=NullPool)
        try:
            with eng0.connect() as conn:
                analyst_dept_id = conn.execute(
                    sa.select(Employee.primary_department_id).where(Employee.id == analyst_emp_id)
                ).scalar_one()
        finally:
            eng0.dispose()
        assert analyst_dept_id is not None

        _grant_tenant_role(
            tenant_a_db_url,
            employee_id=mgr_emp_id,
            department_id=dept_s1,
            permission_codes=[
                ANALYSIS_DATASET_READ,
                ANALYSIS_DATASET_MANAGE,
                ANALYSIS_CANVAS_READ,
                ANALYSIS_CANVAS_MANAGE,
                ANALYSIS_CANVAS_EXECUTE,
                ANALYSIS_PYTHON_AUTHOR,
            ],
        )
        for emp_id in (analyst_emp_id, peer_emp_id):
            _grant_tenant_role(
                tenant_a_db_url,
                employee_id=emp_id,
                department_id=dept_s1,
                permission_codes=[
                    ANALYSIS_DATASET_READ,
                    ANALYSIS_CANVAS_READ,
                    ANALYSIS_CANVAS_MANAGE,
                    ANALYSIS_CANVAS_EXECUTE,
                    ANALYSIS_PYTHON_AUTHOR,
                ],
            )

        app = create_app(settings=settings)
        try:
            with TestClient(app, base_url="https://testserver") as client:
                mgr_headers = _auth(_login_tenant(client, username=mgr_acc.username, tenant_id=tenant_a.tenant_id))
                a1_headers = _auth(_login_tenant(client, username=analyst_acc.username, tenant_id=tenant_a.tenant_id))
                peer_headers = _auth(_login_tenant(client, username=peer_acc.username, tenant_id=tenant_a.tenant_id))

                csv_f1 = "city,store,price\n华东一城,甲,10\n华南二城,乙,90\n"
                csv_f2 = "city,target\n华东一城,100\n华南二城,200\n"

                f1_res = client.post(
                    f"{ANALYSIS}/datasets/file",
                    headers=mgr_headers,
                    json={
                        "name": "主行情文件集",
                        "original_filename": "f1.csv",
                        "batch_label": "批1",
                        "xlsx": _b64(csv_f1),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": [
                            {"index": 1, "name": "city", "kind": "dimension"},
                            {"index": 2, "name": "store", "kind": "dimension"},
                            {"index": 3, "name": "price", "kind": "measure"},
                        ],
                    },
                )
                assert f1_res.status_code == 200, f1_res.text
                f1_id = f1_res.json()["id"]

                f2_res = client.post(
                    f"{ANALYSIS}/datasets/file",
                    headers=mgr_headers,
                    json={
                        "name": "对照目标文件集",
                        "original_filename": "f2.csv",
                        "batch_label": "批1",
                        "xlsx": _b64(csv_f2),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": [
                            {"index": 1, "name": "city", "kind": "dimension"},
                            {"index": 2, "name": "target", "kind": "measure"},
                        ],
                    },
                )
                assert f2_res.status_code == 200, f2_res.text
                f2_id = f2_res.json()["id"]

                def _put_policies(ds_id: str, policies: list[dict[str, object]]) -> None:
                    ver = client.get(f"{ANALYSIS}/datasets/{ds_id}/policies", headers=mgr_headers).json()["version"]
                    r = client.put(
                        f"{ANALYSIS}/datasets/{ds_id}/policies",
                        headers=mgr_headers,
                        json={"version": ver, "policies": policies},
                    )
                    assert r.status_code == 200, r.text

                # --- Blocker 1 API：部门授华南二城隐藏 price（无 combine），个人授华东一城明文+combine+export ---
                _put_policies(
                    f1_id,
                    [
                        {
                            "project_id": None,
                            "grantee_type": "department",
                            "grantee_id": str(analyst_dept_id),
                            "effect": "allow",
                            "row_scope_mode": "business_key",
                            "row_scope_config": {"column": "city", "values": ["华南二城"]},
                            "field_policies": {"price": "hide"},
                            "allowed_operations": ["read", "run"],
                            "model_access_level": "none",
                        },
                        {
                            "project_id": None,
                            "grantee_type": "employee",
                            "grantee_id": str(analyst_emp_id),
                            "effect": "allow",
                            "row_scope_mode": "business_key",
                            "row_scope_config": {"column": "city", "values": ["华东一城"]},
                            "field_policies": {},
                            "allowed_operations": ["read", "run", "combine", "export"],
                            "model_access_level": "detail",
                        },
                    ],
                )
                _put_policies(
                    f2_id,
                    [
                        {
                            "project_id": None,
                            "grantee_type": "employee",
                            "grantee_id": str(analyst_emp_id),
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "row_scope_config": {},
                            "field_policies": {},
                            "allowed_operations": ["read", "run", "combine", "code", "export"],
                            "model_access_level": "summary",
                        },
                        {
                            "project_id": None,
                            "grantee_type": "employee",
                            "grantee_id": str(peer_emp_id),
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "row_scope_config": {},
                            "field_policies": {},
                            "allowed_operations": ["read", "run", "combine", "code"],
                            "model_access_level": "summary",
                        },
                    ],
                )

                c_single = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=a1_headers,
                    json={
                        "name": "交叠授权行级验证",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {"id": "src", "type": "dataset", "config_version": 1, "config": {"dataset_id": f1_id}}
                            ],
                            "edges": [],
                        },
                    },
                )
                assert c_single.status_code == 200, c_single.text
                c_single_id = c_single.json()["id"]

                run_single = client.post(
                    f"{ANALYSIS}/canvases/{c_single_id}/execute",
                    headers=a1_headers,
                    json={"run_id": str(uuid4()), "version": 1},
                )
                assert run_single.status_code == 200, run_single.text
                rows_by_city = {r["city"]: r["price"] for r in run_single.json()["nodes"][0]["rows"]}
                assert rows_by_city == {"华东一城": 10, "华南二城": None}

                # 尝试将交叠授权的 F1（华南二城无 combine）与 F2 组合，必须被拦截
                join_denied = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=a1_headers,
                    json={
                        "name": "非法交叠组合反例",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {"id": "s1", "type": "dataset", "config_version": 1, "config": {"dataset_id": f1_id}},
                                {"id": "s2", "type": "dataset", "config_version": 1, "config": {"dataset_id": f2_id}},
                                {
                                    "id": "j1",
                                    "type": "join",
                                    "config_version": 1,
                                    "config": {"left_key": "city", "right_key": "city", "how": "left"},
                                },
                            ],
                            "edges": [
                                {
                                    "id": "e1",
                                    "source": "s1",
                                    "source_port": "output",
                                    "target": "j1",
                                    "target_port": "left",
                                    "ordinal": 0,
                                },
                                {
                                    "id": "e2",
                                    "source": "s2",
                                    "source_port": "output",
                                    "target": "j1",
                                    "target_port": "right",
                                    "ordinal": 0,
                                },
                            ],
                        },
                    },
                )
                assert join_denied.status_code == 403, join_denied.text
                assert any(i["code"] == "combine_forbidden" for i in join_denied.json()["detail"]["issues"])

                # --- Blocker 2 API：即使华南二城明文可读跑，无 export 时导出仅含华东一城 ---
                _put_policies(
                    f1_id,
                    [
                        {
                            "project_id": None,
                            "grantee_type": "department",
                            "grantee_id": str(analyst_dept_id),
                            "effect": "allow",
                            "row_scope_mode": "business_key",
                            "row_scope_config": {"column": "city", "values": ["华南二城"]},
                            "field_policies": {},
                            "allowed_operations": ["read", "run"],
                            "model_access_level": "summary",
                        },
                        {
                            "project_id": None,
                            "grantee_type": "employee",
                            "grantee_id": str(analyst_emp_id),
                            "effect": "allow",
                            "row_scope_mode": "business_key",
                            "row_scope_config": {"column": "city", "values": ["华东一城"]},
                            "field_policies": {},
                            "allowed_operations": ["read", "run", "export"],
                            "model_access_level": "summary",
                        },
                    ],
                )
                exp_narrow = client.post(
                    f"{ANALYSIS}/canvases/{c_single_id}/exports",
                    headers=a1_headers,
                    json={"version": 1, "node_id": "src", "port": "output", "export_format": "csv"},
                )
                assert exp_narrow.status_code == 200, exp_narrow.text
                assert exp_narrow.json()["row_count"] == 1
                exp_narrow_id = exp_narrow.json()["id"]

                dl_narrow = client.get(f"{ANALYSIS}/exports/{exp_narrow_id}/download", headers=a1_headers)
                assert dl_narrow.status_code == 200, dl_narrow.text
                csv_text = dl_narrow.content.decode("utf-8-sig")
                assert "华东一城" in csv_text
                assert "华南二城" not in csv_text
                assert "90" not in csv_text

                # 单独收窄 run 权限（仅华南二城可 run，华东一城仅剩 export 无 run）：下载二次复核必须 403 并记审计
                _put_policies(
                    f1_id,
                    [
                        {
                            "project_id": None,
                            "grantee_type": "department",
                            "grantee_id": str(analyst_dept_id),
                            "effect": "allow",
                            "row_scope_mode": "business_key",
                            "row_scope_config": {"column": "city", "values": ["华南二城"]},
                            "field_policies": {},
                            "allowed_operations": ["read", "run"],
                            "model_access_level": "summary",
                        },
                        {
                            "project_id": None,
                            "grantee_type": "employee",
                            "grantee_id": str(analyst_emp_id),
                            "effect": "allow",
                            "row_scope_mode": "business_key",
                            "row_scope_config": {"column": "city", "values": ["华东一城"]},
                            "field_policies": {},
                            "allowed_operations": ["read", "export"],
                            "model_access_level": "summary",
                        },
                    ],
                )
                dl_disjoint = client.get(f"{ANALYSIS}/exports/{exp_narrow_id}/download", headers=a1_headers)
                assert dl_disjoint.status_code == 403, dl_disjoint.text
                assert dl_disjoint.json()["detail"]["reason"] == "export_run_scope_disjoint"

                # --- Blocker 4 API：数据集 code 许可（含分流 -> 改名 -> 组合 -> SQL/Python） ---
                _put_policies(
                    f1_id,
                    [
                        {
                            "project_id": None,
                            "grantee_type": "employee",
                            "grantee_id": str(mgr_emp_id),
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "row_scope_config": {},
                            "field_policies": {},
                            "allowed_operations": ["read", "run", "combine", "code", "export"],
                            "model_access_level": "summary",
                        },
                        {
                            "project_id": None,
                            "grantee_type": "employee",
                            "grantee_id": str(analyst_emp_id),
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "row_scope_config": {},
                            "field_policies": {},
                            "allowed_operations": ["read", "run", "combine", "export"],
                            "model_access_level": "summary",
                        },
                    ],
                )
                _put_policies(
                    f2_id,
                    [
                        {
                            "project_id": None,
                            "grantee_type": "employee",
                            "grantee_id": str(mgr_emp_id),
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "row_scope_config": {},
                            "field_policies": {},
                            "allowed_operations": ["read", "run", "combine", "code", "export"],
                            "model_access_level": "summary",
                        },
                        {
                            "project_id": None,
                            "grantee_type": "employee",
                            "grantee_id": str(analyst_emp_id),
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "row_scope_config": {},
                            "field_policies": {},
                            "allowed_operations": ["read", "run", "combine", "code", "export"],
                            "model_access_level": "summary",
                        },
                        {
                            "project_id": None,
                            "grantee_type": "employee",
                            "grantee_id": str(peer_emp_id),
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "row_scope_config": {},
                            "field_policies": {},
                            "allowed_operations": ["read", "run", "combine", "code"],
                            "model_access_level": "summary",
                        },
                    ],
                )
                # 管理者（有 code）构建 F1 -> split -> select(改名) -> join(F2) -> sql 画布并共享给赵磊（F1 无 code）
                code_plan = {
                    "schema_version": 2,
                    "nodes": [
                        {"id": "s1", "type": "dataset", "config_version": 1, "config": {"dataset_id": f1_id}},
                        {"id": "s2", "type": "dataset", "config_version": 1, "config": {"dataset_id": f2_id}},
                        {
                            "id": "sp",
                            "type": "split",
                            "config_version": 1,
                            "config": {"column": "price", "op": "ge", "value": 0},
                        },
                        {
                            "id": "sel",
                            "type": "select_rename",
                            "config_version": 1,
                            "config": {"columns": {"city": "region", "price": "amt"}},
                        },
                        {
                            "id": "jn",
                            "type": "join",
                            "config_version": 1,
                            "config": {"left_key": "region", "right_key": "city", "how": "left"},
                        },
                        {
                            "id": "sq",
                            "type": "sql",
                            "config_version": 1,
                            "config": {"sql": 'SELECT sum("amt") FROM dataset', "code_source": "user"},
                        },
                    ],
                    "edges": [
                        {
                            "id": "e1",
                            "source": "s1",
                            "source_port": "output",
                            "target": "sp",
                            "target_port": "main",
                            "ordinal": 0,
                        },
                        {
                            "id": "e2",
                            "source": "sp",
                            "source_port": "matched",
                            "target": "sel",
                            "target_port": "main",
                            "ordinal": 0,
                        },
                        {
                            "id": "e3",
                            "source": "sel",
                            "source_port": "output",
                            "target": "jn",
                            "target_port": "left",
                            "ordinal": 0,
                        },
                        {
                            "id": "e4",
                            "source": "s2",
                            "source_port": "output",
                            "target": "jn",
                            "target_port": "right",
                            "ordinal": 0,
                        },
                        {
                            "id": "e5",
                            "source": "jn",
                            "source_port": "output",
                            "target": "sq",
                            "target_port": "main",
                            "ordinal": 0,
                        },
                    ],
                }
                c_code = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=mgr_headers,
                    json={"name": "代码许可穿透画布", "definition": code_plan},
                )
                assert c_code.status_code == 200, c_code.text
                c_code_id = c_code.json()["id"]
                grant_c = client.put(
                    f"{ANALYSIS}/internal-shares/canvas/{c_code_id}",
                    headers=mgr_headers,
                    json={
                        "expected_version": 1,
                        "items": [
                            {
                                "grantee_type": "employee",
                                "grantee_id": str(gid),
                                "can_view": True,
                                "can_interact": True,
                                "can_run": True,
                                "can_edit": False,
                                "can_export": True,
                                "can_reshare": False,
                            }
                            for gid in (analyst_emp_id, peer_emp_id)
                        ],
                    },
                )
                assert grant_c.status_code == 200, grant_c.text
                c_code_ver = grant_c.json()["asset_version"]

                # 管理者自己先导出 sq，供后续无 code 的赵磊验证 verify
                mgr_code_exp = client.post(
                    f"{ANALYSIS}/canvases/{c_code_id}/exports",
                    headers=mgr_headers,
                    json={"version": c_code_ver, "node_id": "sq", "port": "output", "export_format": "csv"},
                )
                assert mgr_code_exp.status_code == 200, mgr_code_exp.text
                mgr_code_exp_id = mgr_code_exp.json()["id"]

                # 赵磊缺少 F1 的 code 许可：执行、预览、导出均 403，复核返回 insufficient_permission
                f1_ver = client.get(f"{ANALYSIS}/datasets/{f1_id}/policies", headers=mgr_headers).json()["version"]
                f2_ver = client.get(f"{ANALYSIS}/datasets/{f2_id}/policies", headers=mgr_headers).json()["version"]

                run_no_code = client.post(
                    f"{ANALYSIS}/canvases/{c_code_id}/execute",
                    headers=a1_headers,
                    json={"run_id": str(uuid4()), "version": c_code_ver, "node_id": "sq", "port": "output"},
                )
                assert run_no_code.status_code == 403, run_no_code.text

                prev_no_code = client.post(
                    f"{ANALYSIS}/draft/preview",
                    headers=a1_headers,
                    json={
                        "canvas_id": c_code_id,
                        "version": c_code_ver,
                        "dataset_versions": {f1_id: f1_ver, f2_id: f2_ver},
                        "definition": code_plan,
                        "node_id": "sq",
                        "port": "output",
                    },
                )
                assert prev_no_code.status_code == 403, prev_no_code.text

                exp_no_code = client.post(
                    f"{ANALYSIS}/canvases/{c_code_id}/exports",
                    headers=a1_headers,
                    json={"version": c_code_ver, "node_id": "sq", "port": "output", "export_format": "csv"},
                )
                assert exp_no_code.status_code == 403, exp_no_code.text

                ver_no_code = client.post(f"{ANALYSIS}/exports/{mgr_code_exp_id}/verify", headers=a1_headers)
                assert ver_no_code.status_code == 200, ver_no_code.text
                assert ver_no_code.json()["verified"] is False
                assert ver_no_code.json()["status"] == "insufficient_permission"

                # --- Blocker 7 API：多源画布导出关联前节点（sel，只依赖 F1 不依赖 F2）与独立分支，绝不抛 KeyError ---
                _put_policies(
                    f1_id,
                    [
                        {
                            "project_id": None,
                            "grantee_type": "employee",
                            "grantee_id": str(mgr_emp_id),
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "row_scope_config": {},
                            "field_policies": {},
                            "allowed_operations": ["read", "run", "combine", "code", "export"],
                            "model_access_level": "summary",
                        },
                        {
                            "project_id": None,
                            "grantee_type": "employee",
                            "grantee_id": str(peer_emp_id),
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "row_scope_config": {},
                            "field_policies": {},
                            "allowed_operations": ["read", "run", "combine", "code"],
                            "model_access_level": "summary",
                        },
                    ],
                )
                pre_join_exp = client.post(
                    f"{ANALYSIS}/canvases/{c_code_id}/exports",
                    headers=mgr_headers,
                    json={"version": c_code_ver, "node_id": "sel", "port": "output", "export_format": "csv"},
                )
                assert pre_join_exp.status_code == 200, pre_join_exp.text
                pj_body = pre_join_exp.json()
                assert pj_body["row_count"] == 2
                assert [s["dataset_id"] for s in pj_body["evidence"]["sources"]] == [f1_id]

                pj_verify = client.post(f"{ANALYSIS}/exports/{pj_body['id']}/verify", headers=peer_headers)
                assert pj_verify.status_code == 200, pj_verify.text
                assert pj_verify.json()["verified"] is True
                assert pj_verify.json()["status"] == "verified"

                # 独立两分支画布（F1 与 F2 互不相连），导出 F1 入口
                two_branch = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=mgr_headers,
                    json={
                        "name": "独立双分支画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {"id": "b1", "type": "dataset", "config_version": 1, "config": {"dataset_id": f1_id}},
                                {"id": "b2", "type": "dataset", "config_version": 1, "config": {"dataset_id": f2_id}},
                            ],
                            "edges": [],
                        },
                    },
                )
                assert two_branch.status_code == 200, two_branch.text
                tb_id = two_branch.json()["id"]
                tb_grant = client.put(
                    f"{ANALYSIS}/internal-shares/canvas/{tb_id}",
                    headers=mgr_headers,
                    json={
                        "expected_version": 1,
                        "items": [
                            {
                                "grantee_type": "employee",
                                "grantee_id": str(peer_emp_id),
                                "can_view": True,
                                "can_interact": True,
                                "can_run": True,
                                "can_edit": False,
                                "can_export": True,
                                "can_reshare": False,
                            }
                        ],
                    },
                )
                assert tb_grant.status_code == 200, tb_grant.text

                b1_exp = client.post(
                    f"{ANALYSIS}/canvases/{tb_id}/exports",
                    headers=mgr_headers,
                    json={
                        "version": tb_grant.json()["asset_version"],
                        "node_id": "b1",
                        "port": "output",
                        "export_format": "xlsx",
                    },
                )
                assert b1_exp.status_code == 200, b1_exp.text
                assert [s["dataset_id"] for s in b1_exp.json()["evidence"]["sources"]] == [f1_id]
                b1_verify = client.post(f"{ANALYSIS}/exports/{b1_exp.json()['id']}/verify", headers=peer_headers)
                assert b1_verify.status_code == 200, b1_verify.text
                assert b1_verify.json()["verified"] is True
        finally:
            asyncio.run(cleanup_golden_sample(sample))


def test_blocker3_project_dataset_write_blocked_after_removal_demotion_archive_and_legacy_grant(
    platform_admin_url: str,
) -> None:
    """Blocker 3 真实 PG18 回归：撤员、降级、归档及旧对象协作者均不得绕过项目与五级策略改删数据集。"""
    with temporary_platform_database(platform_admin_url) as (_, url):
        sample = asyncio.run(build_golden_sample(url))
        tenant_a = sample.tenants["A"]
        tenant_a_db_url = make_url(url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
        settings = _make_settings(url, secrets.token_hex(32), generate_encryption_key())

        owner_acc = sample.accounts["李华"]
        owner_emp_id = owner_acc.employee_ids_by_tenant["A"]
        editor_acc = sample.accounts["赵磊"]
        editor_emp_id = editor_acc.employee_ids_by_tenant["A"]
        old_collab_acc = sample.accounts["张明"]
        old_collab_emp_id = old_collab_acc.employee_ids_by_tenant["A"]

        dept_s1 = tenant_a.departments["sales_1"]
        for emp_id in (owner_emp_id, editor_emp_id):
            _grant_tenant_role(
                tenant_a_db_url,
                employee_id=emp_id,
                department_id=dept_s1,
                permission_codes=[
                    ANALYSIS_DATASET_READ,
                    ANALYSIS_DATASET_MANAGE,
                    ANALYSIS_CANVAS_READ,
                    ANALYSIS_CANVAS_MANAGE,
                ],
            )
        _grant_tenant_role(
            tenant_a_db_url,
            employee_id=old_collab_emp_id,
            department_id=dept_s1,
            permission_codes=[ANALYSIS_DATASET_READ, ANALYSIS_CANVAS_READ],
        )

        app = create_app(settings=settings)
        try:
            with TestClient(app, base_url="https://testserver") as client:
                owner_h = _auth(_login_tenant(client, username=owner_acc.username, tenant_id=tenant_a.tenant_id))
                editor_h = _auth(_login_tenant(client, username=editor_acc.username, tenant_id=tenant_a.tenant_id))
                old_h = _auth(_login_tenant(client, username=old_collab_acc.username, tenant_id=tenant_a.tenant_id))

                # 1. 创建项目并将赵磊加为 editor，赵磊在项目内创建文件数据集（成为 owner_employee_id）
                proj = client.post(
                    f"{ANALYSIS}/projects",
                    headers=owner_h,
                    json={
                        "name": "受控市场项目",
                        "members": [{"grantee_type": "employee", "grantee_id": str(editor_emp_id), "role": "editor"}],
                    },
                )
                assert proj.status_code == 200, proj.text
                proj_id = proj.json()["id"]
                proj_ver = proj.json()["version"]

                csv_data = "city,price\n华东一城,10\n"
                ds_res = client.post(
                    f"{ANALYSIS}/datasets/file",
                    headers=editor_h,
                    json={
                        "name": "项目行情集",
                        "project_id": proj_id,
                        "original_filename": "p.csv",
                        "batch_label": "批1",
                        "xlsx": _b64(csv_data),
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
                ds_ver = ds_res.json()["version"]

                # 2. 降级为 viewer：原所有者即使仍持全局管理码与 edit 策略，重命名/删除/改策略均 403
                demote = client.put(
                    f"{ANALYSIS}/projects/{proj_id}/members",
                    headers=owner_h,
                    json={
                        "version": proj_ver,
                        "members": [{"grantee_type": "employee", "grantee_id": str(editor_emp_id), "role": "viewer"}],
                    },
                )
                assert demote.status_code == 200, demote.text
                proj_ver = demote.json()["version"]

                assert (
                    client.patch(
                        f"{ANALYSIS}/datasets/{ds_id}",
                        headers=editor_h,
                        json={"version": ds_ver, "name": "降级篡改名"},
                    ).status_code
                    == 403
                )
                assert (
                    client.delete(
                        f"{ANALYSIS}/datasets/{ds_id}",
                        headers=editor_h,
                        params={"version": ds_ver},
                    ).status_code
                    == 403
                )
                assert (
                    client.put(
                        f"{ANALYSIS}/datasets/{ds_id}/policies",
                        headers=editor_h,
                        json={"version": ds_ver, "policies": []},
                    ).status_code
                    == 403
                )

                # 3. 移出项目：原所有者即使持有全局读码与管理码，重命名/删除/查改策略均 404，批次完好无损
                remove = client.put(
                    f"{ANALYSIS}/projects/{proj_id}/members",
                    headers=owner_h,
                    json={"version": proj_ver, "members": []},
                )
                assert remove.status_code == 200, remove.text
                proj_ver = remove.json()["version"]

                assert (
                    client.patch(
                        f"{ANALYSIS}/datasets/{ds_id}",
                        headers=editor_h,
                        json={"version": ds_ver, "name": "撤员篡改名"},
                    ).status_code
                    == 404
                )
                assert (
                    client.delete(
                        f"{ANALYSIS}/datasets/{ds_id}",
                        headers=editor_h,
                        params={"version": ds_ver},
                    ).status_code
                    == 404
                )
                assert client.get(f"{ANALYSIS}/datasets/{ds_id}/policies", headers=editor_h).status_code == 404

                # 4. 归档项目：连项目负责人都不可再改名、删除或改策略（403）
                arch = client.patch(
                    f"{ANALYSIS}/projects/{proj_id}",
                    headers=owner_h,
                    json={"version": proj_ver, "status": "archived"},
                )
                assert arch.status_code == 200, arch.text

                assert (
                    client.patch(
                        f"{ANALYSIS}/datasets/{ds_id}",
                        headers=owner_h,
                        json={"version": ds_ver, "name": "归档篡改名"},
                    ).status_code
                    == 403
                )
                assert (
                    client.delete(
                        f"{ANALYSIS}/datasets/{ds_id}",
                        headers=owner_h,
                        params={"version": ds_ver},
                    ).status_code
                    == 403
                )
                assert (
                    client.put(
                        f"{ANALYSIS}/datasets/{ds_id}/policies",
                        headers=owner_h,
                        json={"version": ds_ver, "policies": []},
                    ).status_code
                    == 403
                )

                # 确认文件批次未被释放
                eng = create_engine(tenant_a_db_url, poolclass=NullPool)
                try:
                    with eng.connect() as conn:
                        active_cnt = conn.execute(
                            sa.select(sa.func.count())
                            .select_from(AnalysisFileBatch)
                            .where(
                                AnalysisFileBatch.dataset_id == UUID(ds_id),
                                AnalysisFileBatch.status == AnalysisFileBatchStatus.ACTIVE.value,
                            )
                        ).scalar_one()
                        assert active_cnt == 1
                finally:
                    eng.dispose()

                # 5. 旧对象协作者（ObjectGrant edit）在五级策略独立文件集上无 edit 策略时，重命名必须 403
                standalone_ds = client.post(
                    f"{ANALYSIS}/datasets/file",
                    headers=owner_h,
                    json={
                        "name": "独立五级文件集",
                        "original_filename": "s.csv",
                        "batch_label": "批1",
                        "xlsx": _b64(csv_data),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": [
                            {"index": 1, "name": "city", "kind": "dimension"},
                            {"index": 2, "name": "price", "kind": "measure"},
                        ],
                        "policies": [
                            {
                                "project_id": None,
                                "grantee_type": "employee",
                                "grantee_id": str(old_collab_emp_id),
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
                assert standalone_ds.status_code == 200, standalone_ds.text
                s_ds_id = standalone_ds.json()["id"]
                s_ds_ver = standalone_ds.json()["version"]

                # 注入残留旧 ObjectGrant(edit) 记录，验证五级策略数据集绝不回退旧协作者编辑权
                eng2 = create_engine(tenant_a_db_url, poolclass=NullPool)
                try:
                    with eng2.begin() as conn:
                        conn.execute(
                            sa.insert(ObjectGrant).values(
                                id=uuid4(),
                                object_type=ObjectGrantObjectType.ANALYSIS_DATASET.value,
                                object_id=UUID(s_ds_id),
                                grantee_type=ObjectGrantGranteeType.EMPLOYEE.value,
                                grantee_id=old_collab_emp_id,
                                include_descendants=False,
                                access_level=ObjectGrantAccessLevel.EDIT.value,
                                granted_by_employee_id=owner_emp_id,
                            )
                        )
                finally:
                    eng2.dispose()

                old_rename = client.patch(
                    f"{ANALYSIS}/datasets/{s_ds_id}",
                    headers=old_h,
                    json={"version": s_ds_ver, "name": "旧协作者绕过改名"},
                )
                assert old_rename.status_code == 403, old_rename.text
        finally:
            asyncio.run(cleanup_golden_sample(sample))


@pytest.mark.parametrize("start_revision", ["ade912340010", "ade912340014"])
def test_blocker6_real_tenant_upgrade_zero_catalog_diff_invalidates_receipt_and_cache(
    platform_admin_url: str,
    start_revision: str,
) -> None:
    """Blocker 6 真实升级回归：无论是从 ade912340010 升级还是从已合入的 ade912340014 增量升级，
    无权限目录差异租户经真实 migrate_tenant 升级（无手动 bump），均自动推进 analysis_datasets.version 与
    policy_version、使未过期旧 AI 凭据失效并经 NOTIFY 淘汰缓存。
    """

    async def _run() -> None:
        with temporary_platform_database(platform_admin_url) as (_, platform_url):
            tenant_id = uuid4()
            tenant_code = f"b6_{uuid4().hex[:8]}"
            tenant_db_name = f"tenant_{tenant_code}"
            admin_acc_id = uuid4()
            plan_id = uuid4()
            dept_a = uuid4()
            emp_a_id = uuid4()
            source_id = uuid4()
            ds_id = uuid4()
            canvas_id = uuid4()
            box = SecretBox(generate_encryption_key())
            fixed_now = datetime(2026, 12, 15, 10, 0, tzinfo=UTC)

            platform_async_url = make_url(platform_url).set(drivername="postgresql+psycopg")
            p_engine = create_async_engine(platform_async_url, poolclass=NullPool)
            p_sf = async_sessionmaker(p_engine, expire_on_commit=False)

            await create_tenant_database(
                platform_admin_url,
                database_name=tenant_db_name,
                tenant_id=tenant_id,
                tenant_code=tenant_code,
            )
            try:
                tenant_sync_url = (
                    make_url(platform_admin_url).set(database=tenant_db_name).render_as_string(hide_password=False)
                )
                # 1. 升级租户库到目标起点版本（升级前基线）
                cfg = Config(str(DEFAULT_ALEMBIC_INI), ini_section=TENANT_ALEMBIC_SECTION)
                sync_eng = create_migration_sync_engine(tenant_sync_url)
                try:
                    with sync_eng.connect() as conn:
                        cfg.attributes["connection"] = conn
                        command.upgrade(cfg, start_revision)
                        conn.commit()
                finally:
                    sync_eng.dispose()

                # 2. 登记平台库租户（schema_revision=start_revision, lifecycle=READY）
                async with p_sf() as p_sess:
                    p_sess.add(
                        Plan(
                            id=plan_id,
                            code=f"p_{tenant_code}",
                            name="回归套餐",
                            status=PlanStatus.ENABLED,
                            permission_codes=list(list_permission_codes(scope=PermissionScope.TENANT)),
                            max_users=100,
                            storage_quota_gb=10,
                        )
                    )
                    p_sess.add(
                        PlatformAccount(
                            id=admin_acc_id,
                            username=f"adm_{tenant_code}",
                            display_name="升级管理员",
                            email=f"adm_{tenant_code}@example.com",
                            password_hash="!",
                            password_change_required=False,
                            status=PlatformAccountStatus.ACTIVE,
                        )
                    )
                    await p_sess.flush()
                    p_sess.add(
                        Tenant(
                            id=tenant_id,
                            code=tenant_code,
                            name="Blocker6 真实升级租户",
                            plan_id=plan_id,
                            lifecycle_status=TenantLifecycleStatus.READY,
                            migration_status=TenantMigrationStatus.COMPLETED,
                            schema_revision=start_revision,
                            database_name=tenant_db_name,
                            initial_admin_account_id=admin_acc_id,
                            initiated_by_account_id=admin_acc_id,
                            ready_at=fixed_now,
                        )
                    )
                    await p_sess.commit()

                # 3. 播种租户权限目录（使其与最新目录零差异！）并播种存量旧外表（version=1），签发旧 AI 凭据
                t_engine = create_async_engine(tenant_sync_url, poolclass=NullPool)
                t_sf = async_sessionmaker(t_engine, expire_on_commit=False)
                plan_perms = frozenset(list_permission_codes(scope=PermissionScope.TENANT))
                try:
                    async with (
                        PolicyChangePublisher(platform_engine=p_engine, cache=None) as seed_pub,
                        t_sf() as t_sess,
                    ):
                        await sync_permission_catalog(
                            t_sess,
                            now=fixed_now,
                            publisher=seed_pub,
                            tenant_id=tenant_id,
                        )
                        t_sess.add(Department(id=dept_a, name="销售A部"))
                        await t_sess.flush()
                        t_sess.add(DepartmentClosure(ancestor_id=dept_a, descendant_id=dept_a, depth=0))
                        t_sess.add(
                            Employee(
                                id=emp_a_id,
                                account_id=admin_acc_id,
                                display_name="销售A",
                                employee_no="E001",
                                primary_department_id=dept_a,
                                employee_type=EmployeeType.MEMBER.value,
                            )
                        )
                        t_sess.add(
                            TenantDataSource(
                                id=source_id,
                                code="legacy_src",
                                name="旧外表源",
                                db_kind=DataSourceDbKind.POSTGRESQL.value,
                                host="127.0.0.1",
                                port=5432,
                                database_name="biz",
                                schema_name="public",
                                username="ro",
                                encrypted_password=b"enc",
                                ssl_mode=DataSourceSslMode.DISABLE.value,
                                allowed_tables=["sales_tbl"],
                                status=DataSourceStatus.ENABLED.value,
                            )
                        )
                        await t_sess.flush()
                        import json as _json

                        if start_revision == "ade912340010":
                            await t_sess.execute(
                                sa.text(
                                    "INSERT INTO analysis_datasets "
                                    "(id, name, owner_employee_id, source_id, definition, version) "
                                    "VALUES (:id, :name, :owner_id, :source_id, CAST(:defn AS jsonb), 1)"
                                ),
                                {
                                    "id": ds_id,
                                    "name": "存量旧外部表",
                                    "owner_id": emp_a_id,
                                    "source_id": source_id,
                                    "defn": _json.dumps(
                                        {
                                            "kind": "external",
                                            "external": {
                                                "source_id": str(source_id),
                                                "table": "sales_tbl",
                                                "department_id_column": "dept_id",
                                                "person_related": False,
                                                "columns": {"amount": "measure"},
                                            },
                                        },
                                        ensure_ascii=False,
                                    ),
                                },
                            )
                        else:
                            await t_sess.execute(
                                sa.text(
                                    "INSERT INTO analysis_datasets "
                                    "(id, name, owner_employee_id, source_id, definition, version, "
                                    "scope_migration_status) "
                                    "VALUES (:id, :name, :owner_id, :source_id, CAST(:defn AS jsonb), 1, "
                                    "'migrated_equivalent')"
                                ),
                                {
                                    "id": ds_id,
                                    "name": "已过0011旧外部表",
                                    "owner_id": emp_a_id,
                                    "source_id": source_id,
                                    "defn": _json.dumps(
                                        {
                                            "kind": "external",
                                            "external": {
                                                "source_id": str(source_id),
                                                "table": "sales_tbl",
                                                "department_id_column": "dept_id",
                                                "person_related": False,
                                                "columns": {"amount": "measure"},
                                            },
                                        },
                                        ensure_ascii=False,
                                    ),
                                },
                            )
                        await t_sess.commit()

                    # 复核升级前权限目录确为零差异，记录升级前 policy_version 并签发未过期旧 AI 凭据
                    async with t_sf() as t_sess:
                        pre_policy_ver = await read_policy_version(t_sess)
                        grants_pre = await load_tenant_grants(
                            t_sess,
                            tenant_id=tenant_id,
                            employee_id=emp_a_id,
                            plan_permissions=plan_perms,
                        )
                        ctx_pre = TenantContext(
                            tenant_id=tenant_id,
                            tenant_code=tenant_code,
                            tenant_name="Blocker6 真实升级租户",
                            account_id=admin_acc_id,
                            employee_id=emp_a_id,
                            session_id=None,
                            session_version=1,
                            plan_permissions=plan_perms,
                            request_id="req-pre",
                            grants=grants_pre,
                        )
                        aad_pre = binding(ctx_pre, canvas_id, 1, {ds_id: 1}, 5)
                        old_token = Receipt(
                            expires=fixed_now + timedelta(minutes=5),
                            facts=Facts(node="N1", suppressed=False, items=()),
                            groups=(),
                            aliases=(),
                        ).seal(box, aad_pre)
                finally:
                    await t_engine.dispose()

                # 4. 建立监听 NOTIFY 的连接与预热 GrantsCache，执行真实 migrate_tenant（绝不手动 bump）
                cache = GrantsCache(max_entries=100)
                cache.begin_calibration()
                cache.finish_calibration(ready_versions={tenant_id: pre_policy_ver})
                cache.set_connected(True)
                _, _, ep = cache.lookup_entry(tenant_id, emp_a_id)
                assert cache.store(tenant_id, emp_a_id, pre_policy_ver, grants_pre.raw, epoch=ep) is True
                assert len(cache) == 1

                conninfo = make_url(platform_url).set(drivername="postgresql").render_as_string(hide_password=False)
                async with await psycopg.AsyncConnection.connect(conninfo, autocommit=True) as listen_conn:
                    await listen_conn.execute(pg_sql.SQL("LISTEN {}").format(pg_sql.Identifier(AUTH_POLICY_CHANNEL)))

                    mig_res = await migrate_tenant(
                        tenant_id,
                        platform_engine=p_engine,
                        migration_database_url=platform_url,
                    )
                    assert mig_res.outcome is TenantMigrationOutcome.SUCCEEDED, mig_res.error_message

                    # 收到真实 NOTIFY 并按 NOTIFY 版本淘汰预热缓存
                    received_notify = False
                    async for notify in listen_conn.notifies(timeout=5.0, stop_after=1):
                        import json

                        payload = json.loads(notify.payload)
                        assert payload["tenant_id"] == str(tenant_id)
                        assert int(payload["policy_version"]) > pre_policy_ver
                        cache.observe_committed_version(tenant_id, int(payload["policy_version"]))
                        received_notify = True
                    assert received_notify is True
                    assert len(cache) == 0

                # 5. 验证升级后数据集版本推进（1 -> 2）、policy_version 推进，且未过期旧凭据立即被拒
                t_engine2 = create_async_engine(tenant_sync_url, poolclass=NullPool)
                t_sf2 = async_sessionmaker(t_engine2, expire_on_commit=False)
                try:
                    async with t_sf2() as t_sess2:
                        post_policy_ver = await read_policy_version(t_sess2)
                        assert post_policy_ver > pre_policy_ver
                        ds_row = await t_sess2.get(AnalysisDataset, ds_id)
                        assert ds_row is not None
                        assert ds_row.version == 2
                        assert ds_row.scope_migration_status == DatasetScopeMigrationStatus.MIGRATED_EQUIVALENT.value

                        grants_post = await load_tenant_grants(
                            t_sess2,
                            tenant_id=tenant_id,
                            employee_id=emp_a_id,
                            plan_permissions=plan_perms,
                        )
                        ctx_post = TenantContext(
                            tenant_id=tenant_id,
                            tenant_code=tenant_code,
                            tenant_name="Blocker6 真实升级租户",
                            account_id=admin_acc_id,
                            employee_id=emp_a_id,
                            session_id=None,
                            session_version=1,
                            plan_permissions=plan_perms,
                            request_id="req-post",
                            grants=grants_post,
                        )
                        aad_post = binding(ctx_post, canvas_id, 1, {ds_id: ds_row.version}, 5)
                        with pytest.raises(AppError) as exc_info:
                            open_evidence(old_token, box, aad_post, lambda: fixed_now)
                        assert exc_info.value.code is ErrorCode.VALIDATION_FAILED
                finally:
                    await t_engine2.dispose()
            finally:
                await p_engine.dispose()
                await drop_tenant_database(
                    platform_admin_url,
                    database_name=tenant_db_name,
                    tenant_id=tenant_id,
                    tenant_code=tenant_code,
                )

    asyncio.run(_run())


def test_blocker4_business_join_propagates_code_allowed_false_unit() -> None:
    """Blocker 4 引擎纵深防御：业务范围关联中右表 code_allowed=False 必须传播至结果 View。"""
    domain_id = uuid4()
    left_view = View(
        name="left_biz",
        frame=pl.DataFrame({ROW_DEPARTMENT: ["biz", "biz"], "sku": ["S1", "S2"], "price": [10.0, 20.0]}),
        dimensions=("sku",),
        measures=frozenset({"price"}),
        person_key=None,
        department_domain=domain_id,
        department_identity=ROW_DEPARTMENT,
        authorized_departments=frozenset({"biz"}),
        scope_kind="business_scope",
        combine_allowed=True,
        cross_source_combine=True,
        code_allowed=True,
    )
    right_view = View(
        name="right_biz",
        frame=pl.DataFrame({ROW_DEPARTMENT: ["biz", "biz"], "sku": ["S1", "S2"], "cost": [5.0, 8.0]}),
        dimensions=("sku",),
        measures=frozenset({"cost"}),
        person_key=None,
        department_domain=domain_id,
        department_identity=ROW_DEPARTMENT,
        authorized_departments=frozenset({"biz"}),
        scope_kind="business_scope",
        combine_allowed=True,
        cross_source_combine=True,
        code_allowed=False,
    )
    node = JoinNode.model_validate(
        {
            "id": "jn",
            "type": "join",
            "config_version": 1,
            "config": {"how": "left", "left_key": "sku", "right_key": "sku"},
        }
    )
    limits = Limits(threshold=5, memory_mb=128, threads=1, timeout_seconds=5.0, max_rows=1000)
    out = engine_combine(node, [EngineState(left_view), EngineState(right_view)], limits)
    assert out.view.code_allowed is False


def test_r2_blocker_a_same_row_hide_and_mask_overlap_blocks_ops_and_model_unit() -> None:
    """R2 阻塞项 A 单元回归：同一行隐藏/脱敏与明文交叠时，绝不得跨策略借用 code、combine 或模型档位。"""
    ds_id = uuid4()
    emp_id = uuid4()
    dept_id = uuid4()
    proj_id = uuid4()

    # 1. 部门整表隐藏 price（含 combine/code/export + detail）+ 个人华东明文（仅 read/run/export + none）
    p_dept_hide = _make_policy(
        dataset_id=ds_id,
        grantee_type=ObjectGrantGranteeType.DEPARTMENT,
        grantee_id=dept_id,
        row_scope_mode=DatasetRowScopeMode.ALL_ROWS,
        field_policies={"price": "hide"},
        allowed_operations=["read", "run", "combine", "code", "export"],
        model_access_level=DatasetModelAccessLevel.DETAIL,
    )
    p_emp_plain = _make_policy(
        dataset_id=ds_id,
        grantee_type=ObjectGrantGranteeType.EMPLOYEE,
        grantee_id=emp_id,
        row_scope_mode=DatasetRowScopeMode.BUSINESS_KEY,
        row_scope_config={"column": "city", "values": ["华东一城"]},
        field_policies={},
        allowed_operations=["read", "run", "export"],
        model_access_level=DatasetModelAccessLevel.NONE,
    )
    run_hide = evaluate_policies_in_memory(
        dataset_project_id=None,
        scope_migration_status=DatasetScopeMigrationStatus.MIGRATED_EQUIVALENT.value,
        policies=[p_dept_hide, p_emp_plain],
        employee_id=emp_id,
        direct_depts={dept_id},
        ancestor_depts={dept_id},
        target_project_id=None,
        required_operation="run",
        all_columns=("city", "price"),
    )
    assert run_hide.allowed is True
    assert "combine" not in run_hide.allowed_operations
    assert "code" not in run_hide.allowed_operations
    assert "export" in run_hide.allowed_operations
    assert run_hide.model_access_level is DatasetModelAccessLevel.NONE

    code_only = evaluate_policies_in_memory(
        dataset_project_id=None,
        scope_migration_status=DatasetScopeMigrationStatus.MIGRATED_EQUIVALENT.value,
        policies=[p_dept_hide, p_emp_plain],
        employee_id=emp_id,
        direct_depts={dept_id},
        ancestor_depts={dept_id},
        target_project_id=None,
        required_operation="code",
        all_columns=("city", "price"),
    )
    combine_only = evaluate_policies_in_memory(
        dataset_project_id=None,
        scope_migration_status=DatasetScopeMigrationStatus.MIGRATED_EQUIVALENT.value,
        policies=[p_dept_hide, p_emp_plain],
        employee_id=emp_id,
        direct_depts={dept_id},
        ancestor_depts={dept_id},
        target_project_id=None,
        required_operation="combine",
        all_columns=("city", "price"),
    )
    assert access_covers_baseline(code_only, run_hide) is False
    assert access_covers_baseline(combine_only, run_hide) is False

    # 2. 全局隐藏 price + 项目个人明文交叠：同样不得借用 combine/code/模型档位
    p_global_hide = _make_policy(
        dataset_id=ds_id,
        project_id=None,
        grantee_type=ObjectGrantGranteeType.DEPARTMENT,
        grantee_id=dept_id,
        row_scope_mode=DatasetRowScopeMode.ALL_ROWS,
        field_policies={"price": "hide"},
        allowed_operations=["read", "run", "combine", "code", "export"],
        model_access_level=DatasetModelAccessLevel.DETAIL,
    )
    p_proj_plain = _make_policy(
        dataset_id=ds_id,
        project_id=proj_id,
        grantee_type=ObjectGrantGranteeType.EMPLOYEE,
        grantee_id=emp_id,
        row_scope_mode=DatasetRowScopeMode.BUSINESS_KEY,
        row_scope_config={"column": "city", "values": ["华东一城"]},
        field_policies={},
        allowed_operations=["read", "run", "export"],
        model_access_level=DatasetModelAccessLevel.NONE,
    )
    proj_run_hide = evaluate_policies_in_memory(
        dataset_project_id=proj_id,
        scope_migration_status=DatasetScopeMigrationStatus.MIGRATED_EQUIVALENT.value,
        policies=[p_global_hide, p_proj_plain],
        employee_id=emp_id,
        direct_depts={dept_id},
        ancestor_depts={dept_id},
        target_project_id=proj_id,
        required_operation="run",
        all_columns=("city", "price"),
    )
    assert proj_run_hide.allowed is True
    assert "combine" not in proj_run_hide.allowed_operations
    assert "code" not in proj_run_hide.allowed_operations
    assert proj_run_hide.model_access_level is DatasetModelAccessLevel.NONE

    # 3. 同一行脱敏（mask）+ 明文（plain）交叠（含部门/个人与全局/项目）
    p_dept_mask = _make_policy(
        dataset_id=ds_id,
        grantee_type=ObjectGrantGranteeType.DEPARTMENT,
        grantee_id=dept_id,
        row_scope_mode=DatasetRowScopeMode.ALL_ROWS,
        field_policies={"price": "mask"},
        allowed_operations=["read", "run", "combine", "code", "export"],
        model_access_level=DatasetModelAccessLevel.DETAIL,
    )
    run_mask = evaluate_policies_in_memory(
        dataset_project_id=None,
        scope_migration_status=DatasetScopeMigrationStatus.MIGRATED_EQUIVALENT.value,
        policies=[p_dept_mask, p_emp_plain],
        employee_id=emp_id,
        direct_depts={dept_id},
        ancestor_depts={dept_id},
        target_project_id=None,
        required_operation="run",
        all_columns=("city", "price"),
    )
    assert run_mask.allowed is True
    assert "combine" not in run_mask.allowed_operations
    assert "code" not in run_mask.allowed_operations
    assert run_mask.model_access_level is DatasetModelAccessLevel.NONE

    # 3b. 经模型访问统一判定器验证：同行 hide/mask 与明文交叠后，structure_proposal 与 summary_qa 均拒绝且不外发
    detail_model = ModelAccessCandidate(
        model_id=uuid4(),
        model_name="primary-detail",
        provider_code="dashscope_cn",
        tenant_authorized=True,
        tenant_max_level=DatasetModelAccessLevel.DETAIL,
        is_backup=False,
    )
    for overlap_access in (run_hide, proj_run_hide, run_mask):
        for purpose in ("structure_proposal", "summary_qa"):
            selected, decision = select_qualified_model_candidate(
                [detail_model],
                sources=[
                    SourceAccessInput(
                        source_id=f"dataset:{ds_id}",
                        source_kind="file",
                        policy_model_access_level=overlap_access.model_access_level,
                        has_explicit_policy=True,
                        uses_legacy_object_grants=False,
                        person_related=False,
                    )
                ],
                purpose=purpose,
                tenant_allowed_levels=list(DatasetModelAccessLevel),
            )
            assert selected is None
            assert decision.allowed is False
            assert decision.denied_reason == "policy_tier_insufficient"

    p_proj_plain_schema = _make_policy(
        dataset_id=ds_id,
        project_id=proj_id,
        grantee_type=ObjectGrantGranteeType.EMPLOYEE,
        grantee_id=emp_id,
        row_scope_mode=DatasetRowScopeMode.BUSINESS_KEY,
        row_scope_config={"column": "city", "values": ["华东一城"]},
        field_policies={},
        allowed_operations=["read", "run"],
        model_access_level=DatasetModelAccessLevel.SCHEMA,
    )
    proj_run_mask = evaluate_policies_in_memory(
        dataset_project_id=proj_id,
        scope_migration_status=DatasetScopeMigrationStatus.MIGRATED_EQUIVALENT.value,
        policies=[p_dept_mask, p_proj_plain_schema],
        employee_id=emp_id,
        direct_depts={dept_id},
        ancestor_depts={dept_id},
        target_project_id=proj_id,
        required_operation="run",
        all_columns=("city", "price"),
    )
    assert proj_run_mask.allowed is True
    assert "combine" not in proj_run_mask.allowed_operations
    assert "code" not in proj_run_mask.allowed_operations
    assert proj_run_mask.model_access_level is DatasetModelAccessLevel.SCHEMA

    # 4. 对照组：宽授权本身已给明文与全部操作/summary 时，叠加更窄的脱敏策略不会误拦截
    p_broad_plain = _make_policy(
        dataset_id=ds_id,
        grantee_type=ObjectGrantGranteeType.DEPARTMENT,
        grantee_id=dept_id,
        row_scope_mode=DatasetRowScopeMode.ALL_ROWS,
        field_policies={},
        allowed_operations=["read", "run", "combine", "code", "export"],
        model_access_level=DatasetModelAccessLevel.SUMMARY,
    )
    p_narrow_mask = _make_policy(
        dataset_id=ds_id,
        grantee_type=ObjectGrantGranteeType.EMPLOYEE,
        grantee_id=emp_id,
        row_scope_mode=DatasetRowScopeMode.BUSINESS_KEY,
        row_scope_config={"column": "city", "values": ["华东一城"]},
        field_policies={"price": "mask"},
        allowed_operations=["read", "run"],
        model_access_level=DatasetModelAccessLevel.NONE,
    )
    run_superset = evaluate_policies_in_memory(
        dataset_project_id=None,
        scope_migration_status=DatasetScopeMigrationStatus.MIGRATED_EQUIVALENT.value,
        policies=[p_broad_plain, p_narrow_mask],
        employee_id=emp_id,
        direct_depts={dept_id},
        ancestor_depts={dept_id},
        target_project_id=None,
        required_operation="run",
        all_columns=("city", "price"),
    )
    assert run_superset.allowed is True
    assert {"combine", "code", "export"} <= run_superset.allowed_operations
    assert run_superset.model_access_level is DatasetModelAccessLevel.SUMMARY


def test_r2_blockers_a_and_b_same_row_stitching_and_export_op_revocation_api(
    platform_admin_url: str,
) -> None:
    """R2 阻塞项 A & B 真实 PG18 HTTP 端到端回归：
    - A：同一行隐藏/脱敏与明文交叠时，执行、预览、导出组合与 SQL 代码均 403；
    - B：单撤 code、单撤 combine 或收窄 code 字段可见性后旧导出不可下载（403），未用这些操作的普通导出仍可下载（200）。
    """
    with temporary_platform_database(platform_admin_url) as (_, url):
        sample = asyncio.run(build_golden_sample(url))
        tenant_a = sample.tenants["A"]
        tenant_a_db_url = make_url(url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
        settings = _make_settings(url, secrets.token_hex(32), generate_encryption_key())

        mgr_acc = sample.accounts["李华"]
        mgr_emp_id = mgr_acc.employee_ids_by_tenant["A"]
        analyst_acc = sample.accounts["赵磊"]
        analyst_emp_id = analyst_acc.employee_ids_by_tenant["A"]
        peer_acc = sample.accounts["张明"]
        peer_emp_id = peer_acc.employee_ids_by_tenant["A"]
        dept_s1 = tenant_a.departments["sales_1"]
        dept_s2 = tenant_a.departments["sales_2"]

        _grant_tenant_role(
            tenant_a_db_url,
            employee_id=mgr_emp_id,
            department_id=dept_s1,
            permission_codes=[
                ANALYSIS_DATASET_READ,
                ANALYSIS_DATASET_MANAGE,
                ANALYSIS_CANVAS_READ,
                ANALYSIS_CANVAS_MANAGE,
                ANALYSIS_CANVAS_EXECUTE,
            ],
        )
        for emp_id in (analyst_emp_id, peer_emp_id):
            _grant_tenant_role(
                tenant_a_db_url,
                employee_id=emp_id,
                department_id=dept_s1,
                permission_codes=[ANALYSIS_DATASET_READ, ANALYSIS_CANVAS_READ, ANALYSIS_CANVAS_EXECUTE],
            )

        app = create_app(settings=settings)
        try:
            with TestClient(app, base_url="https://testserver") as client:
                mgr_headers = _auth(_login_tenant(client, username=mgr_acc.username, tenant_id=tenant_a.tenant_id))
                a1_headers = _auth(_login_tenant(client, username=analyst_acc.username, tenant_id=tenant_a.tenant_id))
                peer_headers = _auth(_login_tenant(client, username=peer_acc.username, tenant_id=tenant_a.tenant_id))

                f1_resp = client.post(
                    f"{ANALYSIS}/datasets/file",
                    headers=mgr_headers,
                    json={
                        "name": "R2价格表",
                        "original_filename": "r2_prices.csv",
                        "batch_label": "批1",
                        "xlsx": _b64("city,price\n华东一城,10\n华北二城,90\n"),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": [
                            {"index": 1, "name": "city", "kind": "dimension"},
                            {"index": 2, "name": "price", "kind": "measure"},
                        ],
                    },
                )
                assert f1_resp.status_code == 200, f1_resp.text
                f1_id = f1_resp.json()["id"]

                f2_resp = client.post(
                    f"{ANALYSIS}/datasets/file",
                    headers=mgr_headers,
                    json={
                        "name": "R2权重表",
                        "original_filename": "r2_weights.csv",
                        "batch_label": "批1",
                        "xlsx": _b64("city,weight\n华东一城,1\n华北二城,2\n"),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": [
                            {"index": 1, "name": "city", "kind": "dimension"},
                            {"index": 2, "name": "weight", "kind": "measure"},
                        ],
                    },
                )
                assert f2_resp.status_code == 200, f2_resp.text
                f2_id = f2_resp.json()["id"]

                def _put_policies(ds_id: str, policies: list[dict[str, object]]) -> int:
                    cur = client.get(f"{ANALYSIS}/datasets/{ds_id}/policies", headers=mgr_headers)
                    assert cur.status_code == 200, cur.text
                    put = client.put(
                        f"{ANALYSIS}/datasets/{ds_id}/policies",
                        headers=mgr_headers,
                        json={"version": cur.json()["version"], "policies": policies},
                    )
                    assert put.status_code == 200, put.text
                    return int(
                        client.get(f"{ANALYSIS}/datasets/{ds_id}/policies", headers=mgr_headers).json()["version"]
                    )

                full_mgr_policy: dict[str, object] = {
                    "project_id": None,
                    "grantee_type": "employee",
                    "grantee_id": str(mgr_emp_id),
                    "effect": "allow",
                    "row_scope_mode": "all_rows",
                    "row_scope_config": {},
                    "field_policies": {},
                    "allowed_operations": ["read", "run", "combine", "code", "export"],
                    "model_access_level": "summary",
                }
                _put_policies(f1_id, [full_mgr_policy])
                _put_policies(
                    f2_id,
                    [
                        full_mgr_policy,
                        {
                            "project_id": None,
                            "grantee_type": "employee",
                            "grantee_id": str(analyst_emp_id),
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "row_scope_config": {},
                            "field_policies": {},
                            "allowed_operations": ["read", "run", "combine", "code", "export"],
                            "model_access_level": "summary",
                        },
                        {
                            "project_id": None,
                            "grantee_type": "employee",
                            "grantee_id": str(peer_emp_id),
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "row_scope_config": {},
                            "field_policies": {},
                            "allowed_operations": ["read", "run", "combine"],
                            "model_access_level": "summary",
                        },
                    ],
                )

                pipeline = {
                    "schema_version": 2,
                    "nodes": [
                        {"id": "s1", "type": "dataset", "config_version": 1, "config": {"dataset_id": f1_id}},
                        {"id": "s2", "type": "dataset", "config_version": 1, "config": {"dataset_id": f2_id}},
                        {
                            "id": "sp",
                            "type": "split",
                            "config_version": 1,
                            "config": {"column": "price", "op": "ge", "value": 0},
                        },
                        {
                            "id": "sel",
                            "type": "select_rename",
                            "config_version": 1,
                            "config": {"columns": {"city": "region", "price": "amt"}},
                        },
                        {
                            "id": "jn",
                            "type": "join",
                            "config_version": 1,
                            "config": {"left_key": "region", "right_key": "city", "how": "left"},
                        },
                        {
                            "id": "sq",
                            "type": "sql",
                            "config_version": 1,
                            "config": {"sql": 'SELECT sum("amt") FROM dataset', "code_source": "user"},
                        },
                    ],
                    "edges": [
                        {
                            "id": "e1",
                            "source": "s1",
                            "source_port": "output",
                            "target": "sp",
                            "target_port": "main",
                            "ordinal": 0,
                        },
                        {
                            "id": "e2",
                            "source": "sp",
                            "source_port": "matched",
                            "target": "sel",
                            "target_port": "main",
                            "ordinal": 0,
                        },
                        {
                            "id": "e3",
                            "source": "sel",
                            "source_port": "output",
                            "target": "jn",
                            "target_port": "left",
                            "ordinal": 0,
                        },
                        {
                            "id": "e4",
                            "source": "s2",
                            "source_port": "output",
                            "target": "jn",
                            "target_port": "right",
                            "ordinal": 0,
                        },
                        {
                            "id": "e5",
                            "source": "jn",
                            "source_port": "output",
                            "target": "sq",
                            "target_port": "main",
                            "ordinal": 0,
                        },
                    ],
                }
                cv = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=mgr_headers,
                    json={"name": "R2复核画布", "definition": pipeline},
                )
                assert cv.status_code == 200, cv.text
                canvas_id = cv.json()["id"]
                grant_cv = client.put(
                    f"{ANALYSIS}/internal-shares/canvas/{canvas_id}",
                    headers=mgr_headers,
                    json={
                        "expected_version": 1,
                        "items": [
                            {
                                "grantee_type": "employee",
                                "grantee_id": str(gid),
                                "can_view": True,
                                "can_interact": True,
                                "can_run": True,
                                "can_edit": False,
                                "can_export": True,
                                "can_reshare": False,
                            }
                            for gid in (analyst_emp_id, peer_emp_id)
                        ],
                    },
                )
                assert grant_cv.status_code == 200, grant_cv.text
                canvas_ver = grant_cv.json()["asset_version"]

                # --- Part A：同一行 hide/mask 与 plain 交叠，严禁借用 combine/code ---
                for broad_field_level in ("hide", "mask"):
                    f1_ver = _put_policies(
                        f1_id,
                        [
                            full_mgr_policy,
                            {
                                "project_id": None,
                                "grantee_type": "department",
                                "grantee_id": str(dept_s2),
                                "effect": "allow",
                                "row_scope_mode": "all_rows",
                                "row_scope_config": {},
                                "field_policies": {"price": broad_field_level},
                                "allowed_operations": ["read", "run", "combine", "code", "export"],
                                "model_access_level": "summary",
                            },
                            {
                                "project_id": None,
                                "grantee_type": "employee",
                                "grantee_id": str(analyst_emp_id),
                                "effect": "allow",
                                "row_scope_mode": "business_key",
                                "row_scope_config": {"column": "city", "values": ["华东一城"]},
                                "field_policies": {},
                                "allowed_operations": ["read", "run", "export"],
                                "model_access_level": "none",
                            },
                        ],
                    )
                    f2_ver = client.get(f"{ANALYSIS}/datasets/{f2_id}/policies", headers=mgr_headers).json()["version"]

                    for node_id in ("sq", "jn"):
                        r_exec = client.post(
                            f"{ANALYSIS}/canvases/{canvas_id}/execute",
                            headers=a1_headers,
                            json={"run_id": str(uuid4()), "version": canvas_ver, "node_id": node_id, "port": "output"},
                        )
                        assert r_exec.status_code == 403, f"{broad_field_level}/{node_id}: {r_exec.text}"

                        r_exp = client.post(
                            f"{ANALYSIS}/canvases/{canvas_id}/exports",
                            headers=a1_headers,
                            json={
                                "version": canvas_ver,
                                "node_id": node_id,
                                "port": "output",
                                "export_format": "csv",
                            },
                        )
                        assert r_exp.status_code == 403, f"{broad_field_level}/{node_id}: {r_exp.text}"

                    r_prev = client.post(
                        f"{ANALYSIS}/draft/preview",
                        headers=a1_headers,
                        json={
                            "canvas_id": canvas_id,
                            "version": canvas_ver,
                            "dataset_versions": {f1_id: f1_ver, f2_id: f2_ver},
                            "definition": pipeline,
                            "node_id": "sq",
                            "port": "output",
                        },
                    )
                    assert r_prev.status_code == 403, f"{broad_field_level}: {r_prev.text}"

                # 对照组：hide+plain 交叠仅导出未用 combine/code 的单源节点 sel 仍可成功（华东有明文，华北置空）
                _put_policies(
                    f1_id,
                    [
                        full_mgr_policy,
                        {
                            "project_id": None,
                            "grantee_type": "department",
                            "grantee_id": str(dept_s2),
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "row_scope_config": {},
                            "field_policies": {"price": "hide"},
                            "allowed_operations": ["read", "run", "combine", "code", "export"],
                            "model_access_level": "summary",
                        },
                        {
                            "project_id": None,
                            "grantee_type": "employee",
                            "grantee_id": str(analyst_emp_id),
                            "effect": "allow",
                            "row_scope_mode": "business_key",
                            "row_scope_config": {"column": "city", "values": ["华东一城"]},
                            "field_policies": {},
                            "allowed_operations": ["read", "run", "export"],
                            "model_access_level": "none",
                        },
                    ],
                )
                sel_ok = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/exports",
                    headers=a1_headers,
                    json={"version": canvas_ver, "node_id": "sel", "port": "output", "export_format": "csv"},
                )
                assert sel_ok.status_code == 200, sel_ok.text

                # --- Part B：单撤 code / combine 或收窄 code/combine 范围后旧导出不可下载；普通导出对照组仍可下载 ---
                _put_policies(
                    f1_id,
                    [
                        full_mgr_policy,
                        {
                            "project_id": None,
                            "grantee_type": "employee",
                            "grantee_id": str(peer_emp_id),
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "row_scope_config": {},
                            "field_policies": {},
                            "allowed_operations": ["read", "run", "combine"],
                            "model_access_level": "summary",
                        },
                    ],
                )
                exp_sql = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/exports",
                    headers=mgr_headers,
                    json={"version": canvas_ver, "node_id": "sq", "port": "output", "export_format": "csv"},
                )
                assert exp_sql.status_code == 200, exp_sql.text
                exp_sql_id = exp_sql.json()["id"]

                exp_join = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/exports",
                    headers=mgr_headers,
                    json={"version": canvas_ver, "node_id": "jn", "port": "output", "export_format": "csv"},
                )
                assert exp_join.status_code == 200, exp_join.text
                exp_join_id = exp_join.json()["id"]

                exp_plain = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/exports",
                    headers=mgr_headers,
                    json={"version": canvas_ver, "node_id": "sel", "port": "output", "export_format": "csv"},
                )
                assert exp_plain.status_code == 200, exp_plain.text
                exp_plain_id = exp_plain.json()["id"]

                # 初始下载全通
                for eid in (exp_sql_id, exp_join_id, exp_plain_id):
                    dl = client.get(f"{ANALYSIS}/exports/{eid}/download", headers=mgr_headers)
                    assert dl.status_code == 200, dl.text

                # 非发起人张明仅有 read/run/combine 而无 export（ADR 0027 / BL-055）：列表隐藏全部导出元数据
                peer_list_no_export = client.get(
                    f"{ANALYSIS}/exports",
                    headers=peer_headers,
                    params={"canvas_id": canvas_id},
                )
                assert peer_list_no_export.status_code == 200, peer_list_no_export.text
                assert {item["id"] for item in peer_list_no_export.json()["items"]} == set()

                # 为张明在两来源补齐 export（仍不给 code）：列表不可见 exp_sql，可见 exp_join 与 exp_plain
                _put_policies(
                    f1_id,
                    [
                        full_mgr_policy,
                        {
                            "project_id": None,
                            "grantee_type": "employee",
                            "grantee_id": str(peer_emp_id),
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "row_scope_config": {},
                            "field_policies": {},
                            "allowed_operations": ["read", "run", "combine", "export"],
                            "model_access_level": "summary",
                        },
                    ],
                )
                _put_policies(
                    f2_id,
                    [
                        full_mgr_policy,
                        {
                            "project_id": None,
                            "grantee_type": "employee",
                            "grantee_id": str(analyst_emp_id),
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "row_scope_config": {},
                            "field_policies": {},
                            "allowed_operations": ["read", "run", "combine", "code", "export"],
                            "model_access_level": "summary",
                        },
                        {
                            "project_id": None,
                            "grantee_type": "employee",
                            "grantee_id": str(peer_emp_id),
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "row_scope_config": {},
                            "field_policies": {},
                            "allowed_operations": ["read", "run", "combine", "export"],
                            "model_access_level": "summary",
                        },
                    ],
                )
                peer_list = client.get(
                    f"{ANALYSIS}/exports",
                    headers=peer_headers,
                    params={"canvas_id": canvas_id},
                )
                assert peer_list.status_code == 200, peer_list.text
                peer_ids = {item["id"] for item in peer_list.json()["items"]}
                assert exp_sql_id not in peer_ids
                assert exp_join_id in peer_ids
                assert exp_plain_id in peer_ids

                # B-1：仅撤销 F1 的 code，保留 ALL_ROWS + 明文 + read/run/combine/export
                _put_policies(
                    f1_id,
                    [
                        {
                            **full_mgr_policy,
                            "allowed_operations": ["read", "run", "combine", "export"],
                        }
                    ],
                )
                re_sql_no_code = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/exports",
                    headers=mgr_headers,
                    json={"version": canvas_ver, "node_id": "sq", "port": "output", "export_format": "csv"},
                )
                assert re_sql_no_code.status_code == 403, re_sql_no_code.text
                dl_sql_no_code = client.get(f"{ANALYSIS}/exports/{exp_sql_id}/download", headers=mgr_headers)
                assert dl_sql_no_code.status_code == 403, dl_sql_no_code.text
                assert dl_sql_no_code.json()["detail"]["reason"] == "code_operation_revoked"
                # 未使用 code 的 join 与普通 sel 导出仍可下载
                assert client.get(f"{ANALYSIS}/exports/{exp_join_id}/download", headers=mgr_headers).status_code == 200
                assert client.get(f"{ANALYSIS}/exports/{exp_plain_id}/download", headers=mgr_headers).status_code == 200

                # B-2：恢复 code 并仅撤销 F1 的 combine
                _put_policies(
                    f1_id,
                    [
                        {
                            **full_mgr_policy,
                            "allowed_operations": ["read", "run", "code", "export"],
                        }
                    ],
                )
                for node_id in ("sq", "jn"):
                    re_no_combine = client.post(
                        f"{ANALYSIS}/canvases/{canvas_id}/exports",
                        headers=mgr_headers,
                        json={"version": canvas_ver, "node_id": node_id, "port": "output", "export_format": "csv"},
                    )
                    assert re_no_combine.status_code == 403, re_no_combine.text
                for eid in (exp_sql_id, exp_join_id):
                    dl_no_combine = client.get(f"{ANALYSIS}/exports/{eid}/download", headers=mgr_headers)
                    assert dl_no_combine.status_code == 403, dl_no_combine.text
                    assert dl_no_combine.json()["detail"]["reason"] == "combine_operation_revoked"
                # 普通导出对照组（sel）不依赖 combine，仍可下载
                assert client.get(f"{ANALYSIS}/exports/{exp_plain_id}/download", headers=mgr_headers).status_code == 200

                # B-3：保留全部行明文 run/combine/export，但部门策略把 code 收窄为隐藏 price（同一行字段收窄）
                _put_policies(
                    f1_id,
                    [
                        {
                            **full_mgr_policy,
                            "field_policies": {},
                            "allowed_operations": ["read", "run", "combine", "export"],
                        },
                        {
                            "project_id": None,
                            "grantee_type": "department",
                            "grantee_id": str(dept_s1),
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "row_scope_config": {},
                            "field_policies": {"price": "hide"},
                            "allowed_operations": ["code"],
                            "model_access_level": "none",
                        },
                    ],
                )
                dl_sql_code_narrow = client.get(f"{ANALYSIS}/exports/{exp_sql_id}/download", headers=mgr_headers)
                assert dl_sql_code_narrow.status_code == 403, dl_sql_code_narrow.text
                assert dl_sql_code_narrow.json()["detail"]["reason"] == "code_scope_narrowed"
                assert client.get(f"{ANALYSIS}/exports/{exp_plain_id}/download", headers=mgr_headers).status_code == 200

                # B-4：保留全部行明文 run/code/export，但部门策略把 combine 收窄到仅华东一城（行范围收窄）
                _put_policies(
                    f1_id,
                    [
                        {
                            **full_mgr_policy,
                            "field_policies": {},
                            "allowed_operations": ["read", "run", "code", "export"],
                        },
                        {
                            "project_id": None,
                            "grantee_type": "department",
                            "grantee_id": str(dept_s1),
                            "effect": "allow",
                            "row_scope_mode": "business_key",
                            "row_scope_config": {"column": "city", "values": ["华东一城"]},
                            "field_policies": {},
                            "allowed_operations": ["combine"],
                            "model_access_level": "none",
                        },
                    ],
                )
                for eid in (exp_sql_id, exp_join_id):
                    dl_combine_narrow = client.get(f"{ANALYSIS}/exports/{eid}/download", headers=mgr_headers)
                    assert dl_combine_narrow.status_code == 403, dl_combine_narrow.text
                    assert dl_combine_narrow.json()["detail"]["reason"] == "combine_scope_narrowed"
                assert client.get(f"{ANALYSIS}/exports/{exp_plain_id}/download", headers=mgr_headers).status_code == 200
        finally:
            asyncio.run(cleanup_golden_sample(sample))
