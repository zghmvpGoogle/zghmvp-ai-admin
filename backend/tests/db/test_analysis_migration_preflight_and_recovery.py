"""真实 PostgreSQL 18 存量分析资产只读盘点、旧外表防放宽基线与冷备恢复演练测试（P1-03 / #310）。"""

import json
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.secret_box import SecretBox, build_secret_aad
from app.db.tenant.analysis import AnalysisCanvas, AnalysisDataset, AnalysisDraft, CanvasDataset
from app.db.tenant.data_sources import DataSourceDbKind, DataSourceSslMode, DataSourceStatus, TenantDataSource
from app.db.tenant.departments import Department
from app.db.tenant.employees import Employee, EmployeeType
from app.db.tenant.object_grants import (
    ObjectGrant,
    ObjectGrantAccessLevel,
    ObjectGrantGranteeType,
    ObjectGrantObjectType,
)
from app.modules.analysis.migration_preflight import (
    PermissionBaselineExpectation,
    compare_permission_baseline,
    inspect_tenant_analysis_inventory,
)
from app.tenancy.backup import (
    dump_database,
    load_and_verify_dump_manifest,
    restore_dump_into_new_database,
)
from tests.conftest import TEST_CONFIG_ENCRYPTION_KEY, temporary_tenant_database
from tests.support.pg import drop_database_force


def _to_async_url(sync_url: str) -> str:
    url = make_url(sync_url)
    return url.set(drivername="postgresql+psycopg").render_as_string(hide_password=False)


@pytest.mark.anyio
async def test_readonly_inventory_classification_blocks_ambiguous_and_matches_after_pg_restore(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """覆盖 ADR 0024 第七节：只读盘点不采集业务行、歧义外表禁放宽、冷备异库恢复后盘点 100% 一致。"""
    box = SecretBox(TEST_CONFIG_ENCRYPTION_KEY)
    secret_marker = "SUPER_SECRET_PG_PASS_NEVER_IN_INVENTORY"
    tenant_id = uuid4()
    root_dept_id = uuid4()
    dept_a_id = uuid4()
    dept_b_id = uuid4()
    deleted_dept_id = uuid4()
    owner_emp_id = uuid4()
    account_id = uuid4()
    ds_enabled_id = uuid4()
    ds_disabled_id = uuid4()

    with temporary_tenant_database(platform_admin_url, use_template=False) as (source_db_name, source_db_url):
        engine = create_async_engine(_to_async_url(source_db_url))
        try:
            session_factory = async_sessionmaker(engine, expire_on_commit=False)
            async with session_factory() as session:
                session.add(Department(id=root_dept_id, name="总部"))
                await session.flush()
                session.add_all(
                    [
                        Department(id=dept_a_id, parent_id=root_dept_id, name="华东业务部"),
                        Department(id=dept_b_id, parent_id=root_dept_id, name="华南业务部"),
                    ]
                )
                await session.flush()
                session.add(
                    Employee(
                        id=owner_emp_id,
                        account_id=account_id,
                        employee_no="001",
                        display_name="基线管理员",
                        employee_type=EmployeeType.MEMBER.value,
                        primary_department_id=dept_a_id,
                    )
                )
                await session.flush()

                enc_pwd = box.encrypt(
                    secret_marker,
                    aad=build_secret_aad(scope="tenant", key="data_source.password", tenant_id=tenant_id),
                )
                session.add_all(
                    [
                        TenantDataSource(
                            id=ds_enabled_id,
                            code="market_pg",
                            name="外部市场库",
                            db_kind=DataSourceDbKind.POSTGRESQL.value,
                            host="127.0.0.1",
                            port=5432,
                            database_name="external_market",
                            schema_name="public",
                            username="ro_market",
                            encrypted_password=enc_pwd,
                            password_last4="TORY",
                            ssl_mode=DataSourceSslMode.PREFER.value,
                            allowed_tables=["store_quotes", "staff_records"],
                            status=DataSourceStatus.ENABLED.value,
                            created_by_employee_id=owner_emp_id,
                        ),
                        TenantDataSource(
                            id=ds_disabled_id,
                            code="legacy_disabled_pg",
                            name="已停用旧库",
                            db_kind=DataSourceDbKind.POSTGRESQL.value,
                            host="127.0.0.1",
                            port=5432,
                            database_name="legacy_market",
                            schema_name="public",
                            username="ro_legacy",
                            encrypted_password=enc_pwd,
                            password_last4="TORY",
                            ssl_mode=DataSourceSslMode.PREFER.value,
                            allowed_tables=["legacy_quotes"],
                            status=DataSourceStatus.DISABLED.value,
                            created_by_employee_id=owner_emp_id,
                        ),
                    ]
                )
                await session.flush()

                ds_emp = AnalysisDataset(
                    id=uuid4(),
                    name="员工内置视图",
                    owner_employee_id=owner_emp_id,
                    source_id=None,
                    definition={"schema_version": 1, "kind": "employees", "external": None},
                    version=1,
                )
                ds_dept = AnalysisDataset(
                    id=uuid4(),
                    name="部门内置视图",
                    owner_employee_id=owner_emp_id,
                    source_id=None,
                    definition={"schema_version": 1, "kind": "departments", "external": None},
                    version=1,
                )
                ds_ext_dept = AnalysisDataset(
                    id=uuid4(),
                    name="旧部门域市场表",
                    owner_employee_id=owner_emp_id,
                    source_id=ds_enabled_id,
                    definition={
                        "schema_version": 1,
                        "kind": "external",
                        "external": {
                            "source_id": str(ds_enabled_id),
                            "table": "store_quotes",
                            "department_id_column": "dept_id",
                            "employee_no_column": None,
                            "person_related": False,
                            "columns": {"brand": "dimension", "price": "measure"},
                        },
                    },
                    version=2,
                )
                ds_ext_person = AnalysisDataset(
                    id=uuid4(),
                    name="涉人工号外表",
                    owner_employee_id=owner_emp_id,
                    source_id=ds_enabled_id,
                    definition={
                        "schema_version": 1,
                        "kind": "external",
                        "external": {
                            "source_id": str(ds_enabled_id),
                            "table": "staff_records",
                            "department_id_column": None,
                            "employee_no_column": "emp_no",
                            "person_related": True,
                            "columns": {"amount": "measure"},
                        },
                    },
                    version=1,
                )
                ds_ext_ambiguous = AnalysisDataset(
                    id=uuid4(),
                    name="已停用源且含悬空授权外表",
                    owner_employee_id=owner_emp_id,
                    source_id=ds_disabled_id,
                    definition={
                        "schema_version": 1,
                        "kind": "external",
                        "external": {
                            "source_id": str(ds_disabled_id),
                            "table": "legacy_quotes",
                            "department_id_column": "dept_id",
                            "employee_no_column": None,
                            "person_related": False,
                            "columns": {"brand": "dimension", "price": "measure"},
                        },
                    },
                    version=1,
                )
                session.add_all([ds_emp, ds_dept, ds_ext_dept, ds_ext_person, ds_ext_ambiguous])
                await session.flush()

                session.add_all(
                    [
                        ObjectGrant(
                            object_type=ObjectGrantObjectType.ANALYSIS_DATASET,
                            object_id=ds_ext_dept.id,
                            grantee_type=ObjectGrantGranteeType.DEPARTMENT.value,
                            grantee_id=dept_a_id,
                            include_descendants=True,
                            access_level=ObjectGrantAccessLevel.READ.value,
                            granted_by_employee_id=owner_emp_id,
                        ),
                        ObjectGrant(
                            object_type=ObjectGrantObjectType.ANALYSIS_DATASET,
                            object_id=ds_ext_ambiguous.id,
                            grantee_type=ObjectGrantGranteeType.DEPARTMENT.value,
                            grantee_id=deleted_dept_id,
                            include_descendants=False,
                            access_level=ObjectGrantAccessLevel.READ.value,
                            granted_by_employee_id=owner_emp_id,
                        ),
                    ]
                )

                py_canvas = AnalysisCanvas(
                    id=uuid4(),
                    name="含签章Python旧外表画布",
                    created_by=owner_emp_id,
                    definition={
                        "schema_version": 2,
                        "nodes": [
                            {
                                "id": "src",
                                "type": "dataset",
                                "config_version": 1,
                                "config": {"dataset_id": str(ds_ext_dept.id)},
                            },
                            {"id": "py", "type": "python", "config_version": 1, "config": {"code": "out = df"}},
                        ],
                        "edges": [],
                    },
                    is_recipe=True,
                    parameters=[],
                    confirmations={"py": {"version": 1, "confirmed_code_sha256": "a" * 64}},
                    python_provenance={},
                    version=1,
                )
                py_canvas.dependencies.append(CanvasDataset(dataset_id=ds_ext_dept.id))

                excel_draft = AnalysisDraft(
                    revision=uuid4(),
                    account_id=account_id,
                    employee_id=owner_emp_id,
                    canvas_id=None,
                    content={
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "xl",
                                    "type": "excel",
                                    "config_version": 1,
                                    "config": {"columns": {"brand": "dimension"}},
                                }
                            ],
                            "edges": [],
                        },
                        "dataset_versions": {},
                        "parameters": [],
                    },
                )
                session.add_all([py_canvas, excel_draft])
                await session.commit()

                inventory_before = await inspect_tenant_analysis_inventory(session)

            # 1. 验证分类与歧义阻断红线
            assert inventory_before.summary == {
                "datasets_total": 5,
                "datasets_builtin_employees": 1,
                "datasets_builtin_departments": 1,
                "datasets_external_person_related": 1,
                "datasets_external_department_domain": 2,
                "datasets_blocked_pending_manual_review": 1,
                "canvases_total": 1,
                "canvases_with_temp_excel": 0,
                "canvases_requiring_python_reconfirmation": 1,
                "drafts_total": 1,
                "drafts_with_temp_excel": 1,
                "grants_total": 2,
                "grants_with_dangling_grantee": 1,
            }
            by_id = {d.dataset_id: d for d in inventory_before.datasets}
            assert by_id[str(ds_emp.id)].disposition == "keep_protected_builtin"
            assert by_id[str(ds_dept.id)].disposition == "keep_builtin_departments"
            assert by_id[str(ds_ext_person.id)].disposition == "keep_person_protected_external"
            assert by_id[str(ds_ext_dept.id)].disposition == "derive_equivalent_department_scope"
            assert by_id[str(ds_ext_ambiguous.id)].disposition == "blocked_pending_manual_review"
            assert set(by_id[str(ds_ext_ambiguous.id)].reasons) == {"data_source_disabled", "dangling_grant_grantee"}
            assert inventory_before.pending_manual_review_dataset_ids == (str(ds_ext_ambiguous.id),)
            assert inventory_before.python_reconfirmation_canvas_ids == (str(py_canvas.id),)

            # 2. 验证盘点输出绝不含连接凭据、密码、表名或名称文本
            serialized = json.dumps(inventory_before.to_safe_dict(), ensure_ascii=False)
            assert secret_marker not in serialized
            assert "ro_market" not in serialized
            assert "外部市场库" not in serialized

            # 3. 真实冷备 + 校验清单 + 异库恢复演练（先验证恢复）
            dump_path = tmp_path / "tenant_baseline.dump"
            manifest = dump_database(
                platform_admin_url,
                database_name=source_db_name,
                output_path=dump_path,
                tenant_code="baseline_drill",
            )
            verified = load_and_verify_dump_manifest(dump_path)
            assert verified.sha256 == manifest.sha256

            restored_db_name = f"zghmvp_restore_drill_{uuid4().hex[:8]}"
            restore_marker = f"p1_03_restore_drill:{restored_db_name}"
            try:
                restore_dump_into_new_database(
                    platform_admin_url,
                    target_database_name=restored_db_name,
                    dump_path=dump_path,
                    identity_comment=restore_marker,
                    recreate_if_exists=False,
                )
                restored_url = (
                    make_url(platform_admin_url).set(database=restored_db_name).render_as_string(hide_password=False)
                )
                restored_engine = create_async_engine(_to_async_url(restored_url))
                try:
                    restored_sf = async_sessionmaker(restored_engine, expire_on_commit=False)
                    async with restored_sf() as restored_session:
                        inventory_after = await inspect_tenant_analysis_inventory(restored_session)
                finally:
                    await restored_engine.dispose()
                assert inventory_after.to_safe_dict() == inventory_before.to_safe_dict()
            finally:
                drop_database_force(platform_admin_url, restored_db_name)
        finally:
            await engine.dispose()


def test_migration_permission_baseline_blocks_scope_widening_and_measure_drift() -> None:
    """覆盖 ADR 0024 迁移验收样例：仅授权 A 部门的用户升级后严禁可见 B 部门数据或统计漂移。"""
    actor = "user-dept-a-only"
    dataset = "ext-store-quotes-ab"
    before = [
        PermissionBaselineExpectation(
            actor_id=actor,
            dataset_id=dataset,
            allowed_department_ids=frozenset({"dept-a"}),
            visible_row_count=3,
            total_measure_value=60.0,
        )
    ]

    exact_after = [
        PermissionBaselineExpectation(
            actor_id=actor,
            dataset_id=dataset,
            allowed_department_ids=frozenset({"dept-a"}),
            visible_row_count=3,
            total_measure_value=60.0,
        )
    ]
    assert compare_permission_baseline(before, exact_after).passed is True

    widened_after = [
        PermissionBaselineExpectation(
            actor_id=actor,
            dataset_id=dataset,
            allowed_department_ids=frozenset({"dept-a", "dept-b"}),
            visible_row_count=4,
            total_measure_value=150.0,
        )
    ]
    report = compare_permission_baseline(before, widened_after)
    assert report.passed is False
    assert any(r.startswith("scope_widened:") and "dept-b" in r for r in report.regressions)
    assert any(r.startswith("row_count_changed:") for r in report.regressions)
    assert any(r.startswith("measure_changed:") for r in report.regressions)
