"""分析五级数据授权判定器与纯 Polars 行/列裁剪引擎单元测试（P1-04 / #311）。"""

from uuid import UUID, uuid4

import polars as pl
import pytest

from app.auth.analysis_access import (
    apply_dataset_row_and_field_policy,
    evaluate_policies_in_memory,
)
from app.auth.field_policy import FieldPolicyLevel
from app.db.tenant.analysis import (
    AnalysisDatasetPolicy,
    DatasetModelAccessLevel,
    DatasetPolicyEffect,
    DatasetRowScopeMode,
    DatasetScopeMigrationStatus,
)
from app.db.tenant.object_grants import ObjectGrantGranteeType


def _policy(
    *,
    dataset_id: UUID,
    grantee_type: ObjectGrantGranteeType,
    grantee_id: UUID,
    project_id: UUID | None = None,
    include_descendants: bool = False,
    effect: DatasetPolicyEffect = DatasetPolicyEffect.ALLOW,
    row_scope_mode: DatasetRowScopeMode = DatasetRowScopeMode.ALL_ROWS,
    row_scope_config: dict[str, object] | None = None,
    field_policies: dict[str, str] | None = None,
    allowed_operations: list[str] | None = None,
    model_access_level: DatasetModelAccessLevel = DatasetModelAccessLevel.SUMMARY,
) -> AnalysisDatasetPolicy:
    return AnalysisDatasetPolicy(
        id=uuid4(),
        dataset_id=dataset_id,
        project_id=project_id,
        grantee_type=grantee_type.value,
        grantee_id=grantee_id,
        include_descendants=include_descendants,
        effect=effect.value,
        row_scope_mode=row_scope_mode.value,
        row_scope_config=row_scope_config or {},
        field_policies=field_policies or {},
        allowed_operations=allowed_operations if allowed_operations is not None else ["read", "run"],
        model_access_level=model_access_level.value,
        granted_by_employee_id=uuid4(),
    )


def test_pending_manual_review_and_unknown_scope_always_denied() -> None:
    ds_id = uuid4()
    emp_id = uuid4()
    allow_all = _policy(
        dataset_id=ds_id,
        grantee_type=ObjectGrantGranteeType.EMPLOYEE,
        grantee_id=emp_id,
        row_scope_mode=DatasetRowScopeMode.ALL_ROWS,
    )

    pending = evaluate_policies_in_memory(
        dataset_project_id=None,
        scope_migration_status=DatasetScopeMigrationStatus.PENDING_MANUAL_REVIEW.value,
        policies=[allow_all],
        employee_id=emp_id,
        direct_depts=set(),
        ancestor_depts=set(),
        target_project_id=None,
        required_operation="read",
        all_columns=("city", "price"),
    )
    assert pending.allowed is False
    assert pending.denied_reason == "pending_manual_review"
    assert pending.hidden_columns == frozenset({"city", "price"})

    # 项目数据集无任何显式策略时一律拒绝，禁止默认全租户可读。
    empty_project = evaluate_policies_in_memory(
        dataset_project_id=uuid4(),
        scope_migration_status=DatasetScopeMigrationStatus.NOT_APPLICABLE.value,
        policies=[],
        employee_id=emp_id,
        direct_depts=set(),
        ancestor_depts=set(),
        target_project_id=None,
        required_operation="read",
        all_columns=("city", "price"),
    )
    assert empty_project.allowed is False
    assert empty_project.denied_reason == "no_matching_policy"

    # 业务键配置残缺时不得降级为整表可读。
    broken_key = _policy(
        dataset_id=ds_id,
        grantee_type=ObjectGrantGranteeType.EMPLOYEE,
        grantee_id=emp_id,
        row_scope_mode=DatasetRowScopeMode.BUSINESS_KEY,
        row_scope_config={"column": "city", "values": []},
    )
    broken = evaluate_policies_in_memory(
        dataset_project_id=None,
        scope_migration_status=DatasetScopeMigrationStatus.MIGRATED_EQUIVALENT.value,
        policies=[broken_key],
        employee_id=emp_id,
        direct_depts=set(),
        ancestor_depts=set(),
        target_project_id=None,
        required_operation="read",
        all_columns=("city", "price"),
    )
    assert broken.allowed is False
    assert broken.denied_reason == "no_matching_policy"


def test_deny_overrides_allow_on_rows_operations_fields_and_model_level() -> None:
    ds_id = uuid4()
    emp_id = uuid4()
    dept_root = uuid4()
    dept_child = uuid4()

    dept_allow = _policy(
        dataset_id=ds_id,
        grantee_type=ObjectGrantGranteeType.DEPARTMENT,
        grantee_id=dept_root,
        include_descendants=True,
        effect=DatasetPolicyEffect.ALLOW,
        row_scope_mode=DatasetRowScopeMode.ALL_ROWS,
        field_policies={"city": "plain", "store": "plain", "price": "plain"},
        allowed_operations=["read", "run", "export"],
        model_access_level=DatasetModelAccessLevel.DETAIL,
    )
    # 拒绝特定区域 + 隐藏 price + 脱敏 store + 压降模型访问档位至 summary + 拒绝 export
    emp_deny = _policy(
        dataset_id=ds_id,
        grantee_type=ObjectGrantGranteeType.EMPLOYEE,
        grantee_id=emp_id,
        effect=DatasetPolicyEffect.DENY,
        row_scope_mode=DatasetRowScopeMode.BUSINESS_KEY,
        row_scope_config={"column": "city", "values": ["华南二城"]},
        field_policies={"price": "hide", "store": "mask"},
        allowed_operations=[],
        model_access_level=DatasetModelAccessLevel.SUMMARY,
    )
    op_deny = _policy(
        dataset_id=ds_id,
        grantee_type=ObjectGrantGranteeType.DEPARTMENT,
        grantee_id=dept_child,
        effect=DatasetPolicyEffect.DENY,
        row_scope_mode=DatasetRowScopeMode.NONE,
        allowed_operations=["export"],
        model_access_level=DatasetModelAccessLevel.DETAIL,
    )

    access = evaluate_policies_in_memory(
        dataset_project_id=None,
        scope_migration_status=DatasetScopeMigrationStatus.MIGRATED_EQUIVALENT.value,
        policies=[dept_allow, emp_deny, op_deny],
        employee_id=emp_id,
        direct_depts={dept_child},
        ancestor_depts={dept_root, dept_child},
        target_project_id=None,
        required_operation="run",
        all_columns=("city", "store", "price"),
    )
    assert access.allowed is True
    assert access.row_scope_mode is DatasetRowScopeMode.ALL_ROWS
    assert len(access.denied_row_groups) == 1
    assert access.field_levels["city"] is FieldPolicyLevel.PLAIN
    assert access.field_levels["store"] is FieldPolicyLevel.MASK
    assert access.field_levels["price"] is FieldPolicyLevel.HIDE
    assert access.model_access_level is DatasetModelAccessLevel.SUMMARY
    assert "export" not in access.allowed_operations

    # 请求被拒操作 export 时直接拦截
    export_check = evaluate_policies_in_memory(
        dataset_project_id=None,
        scope_migration_status=DatasetScopeMigrationStatus.MIGRATED_EQUIVALENT.value,
        policies=[dept_allow, emp_deny, op_deny],
        employee_id=emp_id,
        direct_depts={dept_child},
        ancestor_depts={dept_root, dept_child},
        target_project_id=None,
        required_operation="export",
        all_columns=("city", "store", "price"),
    )
    assert export_check.allowed is False
    assert export_check.denied_reason == "operation_denied"

    frame = pl.DataFrame(
        {
            "city": ["华东一城", "华东一城", "华南二城"],
            "store": ["金桥旗舰店", "甲", "丙店"],
            "price": [10.0, 20.0, 90.0],
        }
    )
    clipped = apply_dataset_row_and_field_policy(frame, access)
    assert clipped.height == 2
    assert set(clipped["city"].to_list()) == {"华东一城"}
    assert "price" not in clipped.columns
    assert clipped["store"].to_list() == ["金***店", "***"]


def test_cross_project_isolation_requires_explicit_target_or_global_grant() -> None:
    ds_id = uuid4()
    proj_a = uuid4()
    proj_b = uuid4()
    emp_id = uuid4()

    proj_a_only = _policy(
        dataset_id=ds_id,
        project_id=proj_a,
        grantee_type=ObjectGrantGranteeType.EMPLOYEE,
        grantee_id=emp_id,
        row_scope_mode=DatasetRowScopeMode.BUSINESS_KEY,
        row_scope_config={"column": "city", "values": ["华东一城"]},
    )

    in_a = evaluate_policies_in_memory(
        dataset_project_id=proj_a,
        scope_migration_status=DatasetScopeMigrationStatus.NOT_APPLICABLE.value,
        policies=[proj_a_only],
        employee_id=emp_id,
        direct_depts=set(),
        ancestor_depts=set(),
        target_project_id=proj_a,
        required_operation="run",
        all_columns=("city", "price"),
    )
    assert in_a.allowed is True

    # 跨到项目 B 或独立分析（None）必须失败
    for other_target in (proj_b, None):
        denied = evaluate_policies_in_memory(
            dataset_project_id=proj_a,
            scope_migration_status=DatasetScopeMigrationStatus.NOT_APPLICABLE.value,
            policies=[proj_a_only],
            employee_id=emp_id,
            direct_depts=set(),
            ancestor_depts=set(),
            target_project_id=other_target,
            required_operation="run",
            all_columns=("city", "price"),
        )
        assert denied.allowed is False
        assert denied.denied_reason == "no_matching_policy"


def test_business_key_row_filtering_and_department_domain_intersection() -> None:
    ds_id = uuid4()
    emp_id = uuid4()
    region_policy = _policy(
        dataset_id=ds_id,
        grantee_type=ObjectGrantGranteeType.EMPLOYEE,
        grantee_id=emp_id,
        row_scope_mode=DatasetRowScopeMode.BUSINESS_KEY,
        row_scope_config={
            "filters": [{"column": "city", "values": ["华东一城"]}, {"column": "brand", "values": ["星辰"]}]
        },
    )
    access = evaluate_policies_in_memory(
        dataset_project_id=None,
        scope_migration_status=DatasetScopeMigrationStatus.MIGRATED_EQUIVALENT.value,
        policies=[region_policy],
        employee_id=emp_id,
        direct_depts=set(),
        ancestor_depts=set(),
        target_project_id=None,
        required_operation="run",
        all_columns=("city", "brand", "price"),
    )
    frame = pl.DataFrame(
        {
            "city": ["华东一城", "华东一城", "华南二城"],
            "brand": ["星辰", "竞品", "星辰"],
            "price": [10.0, 20.0, 30.0],
        }
    )
    clipped = apply_dataset_row_and_field_policy(frame, access)
    assert clipped.height == 1
    assert clipped["price"].to_list() == [pytest.approx(10.0)]


def test_department_domain_deny_excludes_denied_departments_and_fails_closed() -> None:
    ds_id = uuid4()
    emp_id = uuid4()
    dept_a = str(uuid4())
    dept_b = str(uuid4())

    allow_dept = _policy(
        dataset_id=ds_id,
        grantee_type=ObjectGrantGranteeType.EMPLOYEE,
        grantee_id=emp_id,
        effect=DatasetPolicyEffect.ALLOW,
        row_scope_mode=DatasetRowScopeMode.DEPARTMENT_DOMAIN,
        row_scope_config={"column": "dept_id"},
    )
    deny_dept_b = _policy(
        dataset_id=ds_id,
        grantee_type=ObjectGrantGranteeType.EMPLOYEE,
        grantee_id=emp_id,
        effect=DatasetPolicyEffect.DENY,
        row_scope_mode=DatasetRowScopeMode.DEPARTMENT_DOMAIN,
        row_scope_config={"department_ids": [dept_b]},
        allowed_operations=[],
        model_access_level=DatasetModelAccessLevel.DETAIL,
    )

    access = evaluate_policies_in_memory(
        dataset_project_id=None,
        scope_migration_status=DatasetScopeMigrationStatus.MIGRATED_EQUIVALENT.value,
        policies=[allow_dept, deny_dept_b],
        employee_id=emp_id,
        direct_depts=set(),
        ancestor_depts=set(),
        target_project_id=None,
        required_operation="run",
        all_columns=("brand", "price"),
    )
    assert access.allowed is True
    assert access.denied_department_ids == frozenset({dept_b})

    frame = pl.DataFrame(
        {
            "dept_id": [dept_a, dept_a, dept_b],
            "brand": ["星辰", "星辰", "星辰"],
            "price": [10.0, 20.0, 90.0],
        }
    )
    clipped = apply_dataset_row_and_field_policy(
        frame,
        access,
        allowed_department_ids=frozenset({dept_a, dept_b}),
        department_id_column="dept_id",
    )
    assert clipped.height == 2
    assert clipped["price"].to_list() == [pytest.approx(10.0), pytest.approx(20.0)]

    # 部门域拒绝在未指定 department_ids 时按整域拒绝（fail-closed）；传空数组亦拒绝。
    deny_whole_domain = _policy(
        dataset_id=ds_id,
        grantee_type=ObjectGrantGranteeType.EMPLOYEE,
        grantee_id=emp_id,
        effect=DatasetPolicyEffect.DENY,
        row_scope_mode=DatasetRowScopeMode.DEPARTMENT_DOMAIN,
        row_scope_config={},
        allowed_operations=[],
    )
    whole_res = evaluate_policies_in_memory(
        dataset_project_id=None,
        scope_migration_status=DatasetScopeMigrationStatus.MIGRATED_EQUIVALENT.value,
        policies=[allow_dept, deny_whole_domain],
        employee_id=emp_id,
        direct_depts=set(),
        ancestor_depts=set(),
        target_project_id=None,
        required_operation="run",
        all_columns=("brand", "price"),
    )
    assert whole_res.allowed is False
    assert whole_res.denied_reason == "explicit_deny"

    deny_empty = _policy(
        dataset_id=ds_id,
        grantee_type=ObjectGrantGranteeType.EMPLOYEE,
        grantee_id=emp_id,
        effect=DatasetPolicyEffect.DENY,
        row_scope_mode=DatasetRowScopeMode.DEPARTMENT_DOMAIN,
        row_scope_config={"department_ids": []},
        allowed_operations=[],
    )
    empty_res = evaluate_policies_in_memory(
        dataset_project_id=None,
        scope_migration_status=DatasetScopeMigrationStatus.MIGRATED_EQUIVALENT.value,
        policies=[allow_dept, deny_empty],
        employee_id=emp_id,
        direct_depts=set(),
        ancestor_depts=set(),
        target_project_id=None,
        required_operation="run",
        all_columns=("brand", "price"),
    )
    assert empty_res.allowed is False
    assert empty_res.denied_reason == "invalid_deny_scope"
