"""已签定四项分析策略与治理边界（BL-018 / BL-055 / BL-054B / BL-056，ADR 0027）纯单元测试。"""

from __future__ import annotations

from collections.abc import Mapping
from uuid import UUID, uuid4

import polars as pl
import pytest

from app.auth.tenant_audit import TENANT_AUDIT_DETAIL_WHITELIST, TenantAuditAction
from app.engine.analytics.graph import PlanGraph
from app.engine.analytics.org_match import empty_org_lookup
from app.engine.analytics.plan import Plan
from app.engine.analytics.sandbox import ROW_DEPARTMENT, Limits, ScopeKind, View
from app.modules.analysis.export_service import _resolve_snapshot_extra_operations_by_source
from app.modules.analysis.validation import combine_contributing_sources
from app.modules.audit.catalog import AUDIT_DETAIL_FIELD_LABELS, TENANT_ACTION_LABELS

_TENANT_ID = UUID("00000000-0000-4000-8000-000000000101")
_LIMITS = Limits(threshold=5, memory_mb=256, threads=1, timeout_seconds=5, max_rows=1000, source_max_rows=1000)


def _business_view(
    columns: Mapping[str, pl.DataType],
    *,
    measures: set[str] | None = None,
    scope_kind: ScopeKind = "business_scope",
    combine_allowed: bool = True,
    cross_source_combine: bool = True,
    person_key: str | None = None,
) -> View:
    m = frozenset(measures or set())
    dims = tuple(k for k in columns if k not in m)
    schema: dict[str, pl.DataType] = {**columns, ROW_DEPARTMENT: pl.String()}
    frame = pl.DataFrame(schema=schema)
    return View(
        "dataset",
        frame,
        m,
        dims,
        person_key,
        _TENANT_ID,
        ROW_DEPARTMENT,
        frozenset({"scope:test"}),
        scope_kind=scope_kind,
        combine_allowed=combine_allowed,
        cross_source_combine=cross_source_combine,
        code_allowed=True,
        restricted=False,
    )


def _org_match_node(node_id: str = "om", *, left_key: str = "staff_no") -> dict[str, object]:
    return {
        "id": node_id,
        "type": "org_match",
        "config_version": 1,
        "config": {
            "mode": "employee_no",
            "left_key": left_key,
            "on_conflict": "reject",
            "output_prefix": "matched",
        },
    }


def test_bl054b_combine_contributing_sources_covers_direct_and_indirect_org_match_ancestors() -> None:
    """BL-054B：org_match 直接上游、多跳间接上游及多来源汇入上游均计入 combine 必需集，无关并行分支不误计入。"""
    ds_direct = uuid4()
    ds_left_a = uuid4()
    ds_left_b = uuid4()
    ds_parallel = uuid4()

    # 1. 直接 + 多跳间接 + 无关并行分支
    plan_indirect = Plan.model_validate(
        {
            "schema_version": 2,
            "nodes": [
                {"id": "src_a", "type": "dataset", "config_version": 1, "config": {"dataset_id": str(ds_direct)}},
                {
                    "id": "flt",
                    "type": "filter",
                    "config_version": 1,
                    "config": {"column": "city", "op": "eq", "value": "上海"},
                },
                {
                    "id": "frm",
                    "type": "formula",
                    "config_version": 1,
                    "config": {"alias": "price2", "expression": "price * 2"},
                },
                _org_match_node("om"),
                {"id": "src_p", "type": "dataset", "config_version": 1, "config": {"dataset_id": str(ds_parallel)}},
                {
                    "id": "agg_p",
                    "type": "aggregate",
                    "config_version": 1,
                    "config": {
                        "groups": ["city"],
                        "measures": [{"column": "price", "op": "sum", "alias": "total_price"}],
                    },
                },
            ],
            "edges": [
                {
                    "id": "e1",
                    "source": "src_a",
                    "source_port": "output",
                    "target": "flt",
                    "target_port": "main",
                    "ordinal": 0,
                },
                {
                    "id": "e2",
                    "source": "flt",
                    "source_port": "output",
                    "target": "frm",
                    "target_port": "main",
                    "ordinal": 0,
                },
                {
                    "id": "e3",
                    "source": "frm",
                    "source_port": "output",
                    "target": "om",
                    "target_port": "main",
                    "ordinal": 0,
                },
                {
                    "id": "e4",
                    "source": "src_p",
                    "source_port": "output",
                    "target": "agg_p",
                    "target_port": "main",
                    "ordinal": 0,
                },
            ],
        }
    )
    graph_indirect = PlanGraph(plan_indirect)
    assert graph_indirect.issues == []
    assert combine_contributing_sources(graph_indirect) == {ds_direct}

    # 2. 多源关联汇入 org_match（join(ds_left_a, ds_left_b) -> filter -> org_match）
    plan_multi = Plan.model_validate(
        {
            "schema_version": 2,
            "nodes": [
                {"id": "s1", "type": "dataset", "config_version": 1, "config": {"dataset_id": str(ds_left_a)}},
                {"id": "s2", "type": "dataset", "config_version": 1, "config": {"dataset_id": str(ds_left_b)}},
                {
                    "id": "jn",
                    "type": "join",
                    "config_version": 1,
                    "config": {"how": "left", "left_key": "k", "right_key": "k"},
                },
                _org_match_node("om"),
            ],
            "edges": [
                {
                    "id": "e1",
                    "source": "s1",
                    "source_port": "output",
                    "target": "jn",
                    "target_port": "left",
                    "ordinal": 0,
                },
                {
                    "id": "e2",
                    "source": "s2",
                    "source_port": "output",
                    "target": "jn",
                    "target_port": "right",
                    "ordinal": 0,
                },
                {
                    "id": "e3",
                    "source": "jn",
                    "source_port": "output",
                    "target": "om",
                    "target_port": "main",
                    "ordinal": 0,
                },
            ],
        }
    )
    graph_multi = PlanGraph(plan_multi)
    assert graph_multi.issues == []
    assert combine_contributing_sources(graph_multi) == {ds_left_a, ds_left_b}


def test_bl054b_plan_graph_rejects_org_match_without_combine_or_cross_source_combine() -> None:
    """BL-054B：图校验必须阻断无 combine 或仅旧对象授权（cross_source_combine=False）的左表接入 org_match。"""
    ds_id = uuid4()
    plan = Plan.model_validate(
        {
            "schema_version": 2,
            "nodes": [
                {"id": "src", "type": "dataset", "config_version": 1, "config": {"dataset_id": str(ds_id)}},
                {
                    "id": "flt",
                    "type": "filter",
                    "config_version": 1,
                    "config": {"column": "price", "op": "gt", "value": 0},
                },
                _org_match_node("om"),
            ],
            "edges": [
                {
                    "id": "e1",
                    "source": "src",
                    "source_port": "output",
                    "target": "flt",
                    "target_port": "main",
                    "ordinal": 0,
                },
                {
                    "id": "e2",
                    "source": "flt",
                    "source_port": "output",
                    "target": "om",
                    "target_port": "main",
                    "ordinal": 0,
                },
            ],
        }
    )
    om_node = next(n for n in plan.nodes if n.id == "om")
    assert om_node.type == "org_match"
    lookup = {"om": empty_org_lookup(om_node.config)}
    cols = {"staff_no": pl.String(), "city": pl.String(), "price": pl.Float64()}

    # 1. 缺 combine_allowed -> combine_forbidden
    graph_no_combine = PlanGraph(plan)
    graph_no_combine.validate(
        {ds_id: _business_view(cols, measures={"price"}, combine_allowed=False, cross_source_combine=False)},
        [],
        None,
        _LIMITS,
        org_lookups=lookup,
    )
    assert any(i.code == "combine_forbidden" and i.node_id == "om" for i in graph_no_combine.issues)

    # 2. 旧对象授权（combine_allowed=True 但 cross_source_combine=False）-> combine_forbidden
    graph_legacy = PlanGraph(plan)
    graph_legacy.validate(
        {
            ds_id: _business_view(
                cols,
                measures={"price"},
                scope_kind="department_domain",
                combine_allowed=True,
                cross_source_combine=False,
            )
        },
        [],
        None,
        _LIMITS,
        org_lookups=lookup,
    )
    assert any(i.code == "combine_forbidden" and i.node_id == "om" for i in graph_legacy.issues)

    # 3. 完整 combine + cross_source_combine -> 校验通过
    graph_ok = PlanGraph(plan)
    graph_ok.validate(
        {ds_id: _business_view(cols, measures={"price"}, combine_allowed=True, cross_source_combine=True)},
        [],
        None,
        _LIMITS,
        org_lookups=lookup,
    )
    assert graph_ok.issues == []


def test_bl054b_export_snapshot_extra_operations_requires_combine_for_org_match() -> None:
    """BL-054B / BL-055 衔接：即使历史导出证据未显式列出 required_operations，计划含 org_match 仍强制补回 combine。"""
    ds_id = uuid4()
    ev = {
        "node_id": "om",
        "plan_snapshot": {
            "schema_version": 2,
            "nodes": [
                {"id": "src", "type": "dataset", "config_version": 1, "config": {"dataset_id": str(ds_id)}},
                _org_match_node("om"),
            ],
            "edges": [
                {
                    "id": "e1",
                    "source": "src",
                    "source_port": "output",
                    "target": "om",
                    "target_port": "main",
                    "ordinal": 0,
                },
            ],
        },
        "sources": [{"dataset_id": str(ds_id)}],
    }
    extra_ops = _resolve_snapshot_extra_operations_by_source(ev)
    assert extra_ops is not None
    assert "combine" in extra_ops.get(ds_id, ())


def test_bl056_ownership_transfer_audit_action_registered_with_labels() -> None:
    """BL-056：独立资产所有权移交审计动作及明细键必须登记在租户审计白名单与中文目录中。"""
    action = TenantAuditAction.ANALYSIS_ASSET_OWNERSHIP_TRANSFER
    assert action in TENANT_AUDIT_DETAIL_WHITELIST
    assert action in TENANT_ACTION_LABELS
    allowed_keys = TENANT_AUDIT_DETAIL_WHITELIST[action]
    for required_key in (
        "asset_type",
        "asset_id",
        "asset_name",
        "previous_owner_employee_id",
        "new_owner_employee_id",
        "previous_version",
        "new_version",
        "reason",
    ):
        assert required_key in allowed_keys
        assert required_key in AUDIT_DETAIL_FIELD_LABELS


@pytest.mark.parametrize("bad_reason", ["", "   ", "a"])
def test_bl056_ownership_transfer_request_rejects_blank_or_too_short_reason(bad_reason: str) -> None:
    """BL-056：受控移交请求必须校验移交原因非空且不少于 2 字、乐观锁版本 >= 1。"""
    from pydantic import ValidationError

    from app.modules.analysis.governance_schemas import StandaloneAssetOwnershipTransferRequest

    with pytest.raises(ValidationError):
        StandaloneAssetOwnershipTransferRequest(
            target_owner_employee_id=uuid4(),
            expected_version=1,
            reason=bad_reason,
        )
    with pytest.raises(ValidationError):
        StandaloneAssetOwnershipTransferRequest(
            target_owner_employee_id=uuid4(),
            expected_version=0,
            reason="原负责人离职移交",
        )


def test_bl055_source_evidence_validator_rejects_empty_missing_and_invalid_enum_without_500() -> None:
    """BL-055 预审回归：残缺字段基线、缺失文件 input_version/sha256、非法枚举必须封闭返回 False 且绝不抛异常。"""
    from app.modules.analysis.export_service import _has_complete_source_evidence

    ds_id = uuid4()
    valid_sha = "a" * 64
    valid_file_snap = {
        "dataset_id": str(ds_id),
        "kind": "file",
        "input_version": 2,
        "active_batch_sha256s": [valid_sha],
        "declared_columns": ["city", "price"],
        "field_levels": {"city": "plain", "price": "plain"},
        "row_scope_detail": {
            "row_scope_mode": "all_rows",
            "grants": [{"row_scope_mode": "all_rows", "field_levels": {"city": "plain", "price": "plain"}}],
        },
    }
    assert _has_complete_source_evidence([valid_file_snap], {ds_id: ()}) is True

    # 空 field_levels 必须拒绝
    assert _has_complete_source_evidence([{**valid_file_snap, "field_levels": {}}], {ds_id: ()}) is False
    # 缺失文件 input_version 或 active_batch_sha256s 必须拒绝
    assert _has_complete_source_evidence([{**valid_file_snap, "input_version": None}], {ds_id: ()}) is False
    assert _has_complete_source_evidence([{**valid_file_snap, "active_batch_sha256s": []}], {ds_id: ()}) is False
    assert (
        _has_complete_source_evidence([{**valid_file_snap, "active_batch_sha256s": ["not-a-sha"]}], {ds_id: ()})
        is False
    )
    # 非法枚举（field_levels / row_scope_mode / grants 内非法字段等级）必须返回 False，严禁抛 ValueError
    assert _has_complete_source_evidence([{**valid_file_snap, "field_levels": {"city": "BOGUS"}}], {ds_id: ()}) is False
    assert (
        _has_complete_source_evidence(
            [{**valid_file_snap, "row_scope_detail": {"row_scope_mode": "BOGUS_MODE"}}], {ds_id: ()}
        )
        is False
    )
    assert (
        _has_complete_source_evidence(
            [
                {
                    **valid_file_snap,
                    "row_scope_detail": {
                        "row_scope_mode": "all_rows",
                        "grants": [{"row_scope_mode": "all_rows", "field_levels": {"city": "BAD_LEVEL"}}],
                    },
                }
            ],
            {ds_id: ()},
        )
        is False
    )
    # 计划快照包含其他未出现在 sources 中的数据集必须拒绝
    other_ds = uuid4()
    assert _has_complete_source_evidence([valid_file_snap], {ds_id: (), other_ds: ("combine",)}) is False
