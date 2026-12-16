"""Q2-08 (#383) 红-绿单元测试：四档按需选档、纵深脱敏防线、字节截断与缺口拦截。"""

from __future__ import annotations

import json
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast
from uuid import uuid4

import pytest

from app.core.errors import AppError
from app.core.secret_box import SecretBox, generate_encryption_key
from app.db.tenant.analysis import AnalysisAutonomousStep, AnalysisCanvas, DatasetModelAccessLevel
from app.modules.analysis import autonomous_service
from app.modules.analysis.model_access import (
    ModelAccessCandidate,
    SourceAccessInput,
    resolve_effective_model_access,
    select_allowed_tier_within_ceiling,
)
from app.modules.analysis.model_payloads import (
    build_sanitized_row_slice,
    detect_autonomous_requested_tier,
    encrypt_autonomous_sample_rows,
)
from app.modules.analysis.schemas import Plan


def test_sanitized_row_slice_drops_hidden_masks_masked_redacts_pii_and_truncates() -> None:
    rows = [
        {
            "region": "华东区",
            "store": "门店甲 联系 13800138000 / test@example.com / 110105199001011234",
            "dealer_code": "DL-99887766",
            "secret_cost": 999.9,
            "api_key": "sk-live-abcdef1234567890",
            "price": 20.5,
        },
        {
            "region": "华东区",
            "store": "门店乙 备注 13912345678",
            "dealer_code": "DL-11223344",
            "secret_cost": 888.8,
            "api_key": "sk-live-zzzzzz9999999999",
            "price": 30.0,
        },
        {
            "region": "华东区",
            "store": "门店丙",
            "dealer_code": "DL-55667788",
            "secret_cost": 777.7,
            "api_key": "sk-live-yyyyyy1111111111",
            "price": float("nan"),
        },
    ]
    col_to_code = {
        "region": "F1",
        "store": "F2",
        "dealer_code": "F3",
        "api_key": "F4",
        "price": "F5",
    }
    sliced = build_sanitized_row_slice(
        rows=rows,
        col_to_code=col_to_code,
        visible_columns=("region", "store", "dealer_code", "api_key", "price"),
        hidden_columns=frozenset({"secret_cost"}),
        masked_columns=frozenset({"dealer_code"}),
        tier="sample",
        total_rows=120,
        max_rows=2,
        max_bytes=4096,
        person_related=False,
        has_temp_excel=False,
    )
    assert sliced.scope_kind == "sample"
    assert sliced.returned_rows == 2
    assert sliced.total_rows == 120
    assert sliced.truncated is True
    assert "有界抽样" in sliced.sample_limitation
    dumped = str(sliced.rows)
    # 1. hide 列彻底剔除且绝不出现数值或键名
    assert "secret_cost" not in dumped
    assert "999.9" not in dumped
    # 2. mask 列强掩码且绝不出现原文
    assert "DL-99887766" not in dumped
    assert "DL-11223344" not in dumped
    assert "*" in str(sliced.rows[0]["F3"])
    # 3. 自由文本中的手机号/邮箱/身份证与敏感键名均被彻底脱敏
    assert "13800138000" not in dumped
    assert "13912345678" not in dumped
    assert "test@example.com" not in dumped
    assert "110105199001011234" not in dumped
    assert "sk-live-abcdef1234567890" not in dumped
    assert sliced.rows[0]["F4"] == "[已脱敏]"
    # 4. 键名严格为批准列代号 F1..Fn，零真实列名
    assert set(sliced.rows[0].keys()) == {"F1", "F2", "F3", "F4", "F5"}


def test_sanitized_row_slice_rejects_spoofed_mask_and_redacts_numeric_pii_and_first_row_brackets() -> None:
    # 反例：伪装含 ** 或 [已脱敏] 的原文在 mask 列中绝不可放行；数值 int/Decimal 手机号/银行卡同样须脱敏
    rows = [
        {
            "merchant": "**机密商户A",
            "alias_col": "[已脱敏]机密门店B",
            "phone_int": 13800138000,
            "phone_dec": Decimal("13912345678"),
            "card_int": 6222021234567890123,
            "normal_price": Decimal("20.5"),
        }
    ]
    col_to_code = {
        "merchant": "F1",
        "alias_col": "F2",
        "phone_int": "F3",
        "phone_dec": "F4",
        "card_int": "F5",
        "normal_price": "F6",
    }
    sliced = build_sanitized_row_slice(
        rows=rows,
        col_to_code=col_to_code,
        visible_columns=("merchant", "alias_col", "phone_int", "phone_dec", "card_int", "normal_price"),
        hidden_columns=frozenset(),
        masked_columns=frozenset({"merchant", "alias_col"}),
        tier="sample",
        total_rows=1,
        max_rows=10,
        max_bytes=4096,
    )
    dumped = json.dumps(sliced.rows, ensure_ascii=False)
    assert "机密商户A" not in dumped
    assert "机密门店B" not in dumped
    assert sliced.rows[0]["F1"] == "[已脱敏]"
    assert sliced.rows[0]["F2"] == "[已脱敏]"
    assert "13800138000" not in dumped
    assert "13912345678" not in dumped
    assert sliced.rows[0]["F3"] == "[手机号]"
    assert sliced.rows[0]["F4"] == "[手机号]"
    assert sliced.rows[0]["F6"] == 20.5

    # 反例：首行字节预算必须包含 JSON 数组括号 []（单行 serialized 含括号超过 max_bytes 时绝不可超额返回）
    single = [{"a": "1234567890"}]  # [{"F1":"1234567890"}] -> 21 bytes (row alone is 19 bytes)
    tight = build_sanitized_row_slice(
        rows=single,
        col_to_code={"a": "F1"},
        visible_columns=("a",),
        hidden_columns=frozenset(),
        masked_columns=frozenset(),
        tier="sample",
        total_rows=1,
        max_rows=1,
        max_bytes=20,  # 20 >= 19(row), 但 20 < 21(含[])，必须截断而不是超预算返回！
    )
    assert tight.returned_rows == 0
    assert tight.byte_budget_truncated is True
    assert len(json.dumps(tight.rows, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) <= 20


def test_sanitized_row_slice_rejects_person_related_and_temp_excel() -> None:
    rows = [{"region": "华东区", "price": 20}]
    col_to_code = {"region": "F1", "price": "F2"}
    with pytest.raises(AppError):
        build_sanitized_row_slice(
            rows=rows,
            col_to_code=col_to_code,
            visible_columns=("region", "price"),
            hidden_columns=frozenset(),
            masked_columns=frozenset(),
            tier="sample",
            total_rows=1,
            person_related=True,
            has_temp_excel=False,
        )
    with pytest.raises(AppError):
        build_sanitized_row_slice(
            rows=rows,
            col_to_code=col_to_code,
            visible_columns=("region", "price"),
            hidden_columns=frozenset(),
            masked_columns=frozenset(),
            tier="sample",
            total_rows=1,
            person_related=False,
            has_temp_excel=True,
        )


def test_sanitized_row_slice_enforces_utf8_byte_budget() -> None:
    rows = [{"note": f"记录{i}-" + ("数据异常" * 25)} for i in range(20)]
    sliced = build_sanitized_row_slice(
        rows=rows,
        col_to_code={"note": "F1"},
        visible_columns=("note",),
        hidden_columns=frozenset(),
        masked_columns=frozenset(),
        tier="detail",
        total_rows=20,
        max_rows=20,
        max_bytes=400,
        person_related=False,
        has_temp_excel=False,
    )
    assert sliced.scope_kind == "detail_slice"
    assert 1 <= sliced.returned_rows < 20
    assert sliced.byte_budget_truncated is True
    assert sliced.truncated is True
    assert "有界明细分片" in sliced.sample_limitation


def test_tenant_tier_gap_blocks_missing_middle_tiers_and_selects_only_allowed_member() -> None:
    model = ModelAccessCandidate(
        model_id=uuid4(),
        model_name="m-detail",
        provider_code="openai",
        tenant_authorized=True,
        tenant_max_level=DatasetModelAccessLevel.DETAIL,
    )
    src = SourceAccessInput(
        source_id="dataset:1",
        source_kind="external",
        policy_model_access_level=DatasetModelAccessLevel.DETAIL,
        has_explicit_policy=True,
        person_related=False,
    )
    # 租户仅开放 schema 与 detail，刻意关闭 summary 与 sample（缺口子集）
    gap_set = frozenset({DatasetModelAccessLevel.SCHEMA, DatasetModelAccessLevel.DETAIL})

    dec_summary = resolve_effective_model_access(
        candidate=model,
        sources=[src],
        purpose="summary_qa",
        tenant_allowed_levels=gap_set,
    )
    assert dec_summary.allowed is False
    assert dec_summary.denied_reason == "tenant_tier_not_allowed"

    dec_sample = resolve_effective_model_access(
        candidate=model,
        sources=[src],
        purpose="sample_inspect",
        tenant_allowed_levels=gap_set,
    )
    assert dec_sample.allowed is False
    assert dec_sample.denied_reason == "tenant_tier_not_allowed"

    dec_detail = resolve_effective_model_access(
        candidate=model,
        sources=[src],
        purpose="detail_analysis",
        tenant_allowed_levels=gap_set,
    )
    assert dec_detail.allowed is True
    assert dec_detail.effective_level is DatasetModelAccessLevel.DETAIL
    assert dec_detail.requires_per_call_prompt is False

    # 在缺口子集下为需要 summary/sample 的任务向下选取实际允许的最高有效档位时，不得选中被关闭的 summary/sample
    assert (
        select_allowed_tier_within_ceiling(
            ceiling=DatasetModelAccessLevel.DETAIL,
            requested=DatasetModelAccessLevel.SAMPLE,
            tenant_allowed_levels=gap_set,
        )
        is DatasetModelAccessLevel.SCHEMA
    )
    assert (
        select_allowed_tier_within_ceiling(
            ceiling=DatasetModelAccessLevel.DETAIL,
            requested=DatasetModelAccessLevel.DETAIL,
            tenant_allowed_levels=gap_set,
        )
        is DatasetModelAccessLevel.DETAIL
    )


def test_detect_autonomous_requested_tier_defaults_to_summary_and_upgrades_on_demand() -> None:
    assert detect_autonomous_requested_tier("按品牌统计华东区均价并排查异常", None) is DatasetModelAccessLevel.SUMMARY
    assert detect_autonomous_requested_tier("抽样诊断脏值和清洗规则异常记录", None) is DatasetModelAccessLevel.SAMPLE
    assert detect_autonomous_requested_tier("核对明细分片逐行差异记录", None) is DatasetModelAccessLevel.DETAIL
    assert detect_autonomous_requested_tier("常规巡检", "抽样检查异常记录") is DatasetModelAccessLevel.SAMPLE
    assert detect_autonomous_requested_tier("常规巡检", "逐行核对明细记录") is DatasetModelAccessLevel.DETAIL
    # 反例：否定、收紧与含糊表达绝不可误升档，且当前步指令收紧必须优先于全局目标
    assert detect_autonomous_requested_tier("不要抽样，只看汇总", None) is DatasetModelAccessLevel.SUMMARY
    assert detect_autonomous_requested_tier("不要查看明细，分析品牌均价", None) is DatasetModelAccessLevel.SUMMARY
    assert detect_autonomous_requested_tier("不确定要不要看明细记录", None) is DatasetModelAccessLevel.SUMMARY
    assert (
        detect_autonomous_requested_tier("核对明细分片逐行差异记录", "不要查看明细，只看汇总")
        is DatasetModelAccessLevel.SUMMARY
    )
    assert (
        detect_autonomous_requested_tier("抽样诊断脏值异常记录", "不要抽样，改看汇总")
        is DatasetModelAccessLevel.SUMMARY
    )
    assert detect_autonomous_requested_tier("核对明细分片", "仅看结构") is DatasetModelAccessLevel.SCHEMA
    assert (
        detect_autonomous_requested_tier("核对明细分片", "不要查看明细，改为抽样诊断脏值")
        is DatasetModelAccessLevel.SAMPLE
    )


def test_autonomous_decision_context_strips_unauthorized_summary_on_gap_and_empty_set_and_sample_downgrade() -> None:
    """回归：缺口 schema+detail 逐项剔除未授权汇总；显式空集合绝不回退全档；降档发 sample 绝不声称未发行数据。"""
    # 1. 显式空集合 frozenset() 严禁被 falsy 当成全部档位
    assert (
        select_allowed_tier_within_ceiling(
            ceiling=DatasetModelAccessLevel.DETAIL,
            requested=DatasetModelAccessLevel.DETAIL,
            tenant_allowed_levels=frozenset(),
        )
        is DatasetModelAccessLevel.NONE
    )

    secret_box = SecretBox(generate_encryption_key())
    tenant_id = uuid4()
    task_id = uuid4()
    ds_id = str(uuid4())
    auth_sig = "sig-q208-gap-check"

    working_plan: dict[str, Any] = {
        "schema_version": 2,
        "nodes": [
            {"id": "src", "type": "dataset", "config_version": 1, "config": {"dataset_id": ds_id}},
            {
                "id": "agg_old",
                "type": "aggregate",
                "config_version": 1,
                "config": {"groups": ["region"], "measures": [{"op": "avg", "column": "price", "alias": "avg_price"}]},
            },
            {
                "id": "flt_slice",
                "type": "filter",
                "config_version": 1,
                "config": {"column": "region", "op": "eq", "value": "华东区"},
            },
        ],
        "edges": [
            {
                "id": "e1",
                "source": "src",
                "source_port": "output",
                "target": "agg_old",
                "target_port": "main",
                "ordinal": 0,
            },
            {
                "id": "e2",
                "source": "src",
                "source_port": "output",
                "target": "flt_slice",
                "target_port": "main",
                "ordinal": 0,
            },
        ],
    }

    cipher = encrypt_autonomous_sample_rows(
        secret_box,
        rows=[{"region": "华东区", "price": 20.5}, {"region": "华东区", "price": 25.0}],
        total_rows=120,
        columns={"region": "dimension", "price": "measure"},
        byte_truncated=False,
        tenant_id=tenant_id,
        task_id=task_id,
        step_no=2,
        auth_scope_sha256=auth_sig,
    )

    step_old_agg = cast(
        AnalysisAutonomousStep,
        SimpleNamespace(
            step_no=1,
            action_kind="add_summary",
            status="completed",
            evidence_json={
                "nodes_executed": True,
                "added_node_id": "agg_old",
                "execution_summary": {
                    "target_node_id": "agg_old",
                    "node_type": "aggregate",
                    "output_row_count": 2,
                    "row_delta": -118,
                    "suppressed": False,
                    "small_groups": 0,
                    "group_rows": [{"keys": {"region": "华东区"}, "metrics": {"avg_price": 22.75}}],
                },
            },
        ),
    )
    step_with_slice = cast(
        AnalysisAutonomousStep,
        SimpleNamespace(
            step_no=2,
            action_kind="add_filter",
            status="completed",
            evidence_json={
                "nodes_executed": True,
                "added_node_id": "flt_slice",
                "execution_summary": {
                    "target_node_id": "flt_slice",
                    "node_type": "filter",
                    "output_row_count": 120,
                    "row_delta": -30,
                    "suppressed": False,
                    "small_groups": 0,
                    "metric_stats": {"price": {"avg": 22.75, "min": 18.0, "max": 30.0}},
                    "sanitized_rows_ciphertext": cipher,
                },
            },
        ),
    )

    def _make_ctx(
        *,
        ceiling: DatasetModelAccessLevel,
        tenant_allowed_levels: frozenset[DatasetModelAccessLevel],
    ) -> autonomous_service._AutonomousCanvasContext:
        src_spec = autonomous_service._AutonomousSourceSpec(
            node_id="src",
            port="output",
            source_name="市场采价",
            dimensions=("region",),
            measures=("price",),
            person_related=False,
        )
        return autonomous_service._AutonomousCanvasContext(
            canvas=cast(AnalysisCanvas, SimpleNamespace(id=uuid4(), version=1, project_id=None)),
            plan=Plan.model_validate(working_plan),
            can_edit_canvas=True,
            project_archived=False,
            source_node_id="src",
            source_nodes=(src_spec,),
            dimensions=("region",),
            measures=("price",),
            person_related=False,
            source_count=1,
            model_access_level_ceiling=ceiling,
            auth_scope_sha256=auth_sig,
            tenant_allowed_levels=tenant_allowed_levels,
        )

    # 2. 缺口子集 schema+detail（未开 summary）且同时存在旧汇总步骤与新切片步骤：
    # 实发载荷必须彻底剔除旧汇总步骤的 full、groups、metric_stats 均值、row_count 与 row_delta！
    gap_ctx = _make_ctx(
        ceiling=DatasetModelAccessLevel.DETAIL,
        tenant_allowed_levels=frozenset({DatasetModelAccessLevel.SCHEMA, DatasetModelAccessLevel.DETAIL}),
    )
    encoded_gap, codebook_gap = autonomous_service._build_autonomous_decision_context(
        mode="autonomous",
        goal="按 region 逐行核对 price 明细分片异常记录",
        instruction="核对明细分片记录",
        requested_action=None,
        requested_source_node_id=None,
        requested_source_port=None,
        working_plan=working_plan,
        completed_steps=[step_old_agg, step_with_slice],
        canvas_ctx=gap_ctx,
        effective_ceiling=DatasetModelAccessLevel.DETAIL,
        used_steps=2,
        max_steps=6,
        secret_box=secret_box,
        tenant_id=tenant_id,
        task_id=task_id,
    )
    assert encoded_gap.effective_level == "detail"
    assert codebook_gap.actual_data_scope_kind == "detail_slice"
    # 仅保留带切片的 step 2，彻底丢弃旧汇总 step 1（无 full）
    assert len(encoded_gap.execution_evidence) == 1
    ev_gap = encoded_gap.execution_evidence[0]
    assert ev_gap.step_no == 2
    assert ev_gap.scope_kind == "detail_slice"
    assert ev_gap.groups == ()
    assert ev_gap.row_count is None
    assert ev_gap.row_delta is None
    assert ev_gap.small_groups == 0
    assert len(ev_gap.sample_rows) == 2
    wire_gap_text = encoded_gap.model_dump_json()
    assert '"full"' not in wire_gap_text
    assert "22.75" not in wire_gap_text
    assert "120" not in wire_gap_text  # 连 sample_limitation 也不暴露全表总行数统计

    # 3. 显式空集合 frozenset()：零汇总、零行数据，绝不回退全档位
    empty_ctx = _make_ctx(
        ceiling=DatasetModelAccessLevel.DETAIL,
        tenant_allowed_levels=frozenset(),
    )
    encoded_empty, codebook_empty = autonomous_service._build_autonomous_decision_context(
        mode="autonomous",
        goal="按 region 逐行核对 price 明细分片异常记录",
        instruction="核对明细分片记录",
        requested_action=None,
        requested_source_node_id=None,
        requested_source_port=None,
        working_plan=working_plan,
        completed_steps=[step_old_agg, step_with_slice],
        canvas_ctx=empty_ctx,
        effective_ceiling=DatasetModelAccessLevel.DETAIL,
        used_steps=2,
        max_steps=6,
        secret_box=secret_box,
        tenant_id=tenant_id,
        task_id=task_id,
    )
    assert encoded_empty.effective_level == "schema"
    assert encoded_empty.execution_evidence == ()
    assert codebook_empty.actual_data_scope_kind == "schema_only"

    # 4. 策略上限 sample 但用户请求 detail：降档后实际发送了 sample_rows，绝不能误报「未外发任何行数据」
    sample_ctx = _make_ctx(
        ceiling=DatasetModelAccessLevel.SAMPLE,
        tenant_allowed_levels=frozenset(
            {DatasetModelAccessLevel.SCHEMA, DatasetModelAccessLevel.SUMMARY, DatasetModelAccessLevel.SAMPLE}
        ),
    )
    encoded_down, codebook_down = autonomous_service._build_autonomous_decision_context(
        mode="autonomous",
        goal="按 region 逐行核对 price 明细分片异常记录",
        instruction="逐行核对明细分片记录",
        requested_action=None,
        requested_source_node_id=None,
        requested_source_port=None,
        working_plan=working_plan,
        completed_steps=[step_old_agg, step_with_slice],
        canvas_ctx=sample_ctx,
        effective_ceiling=DatasetModelAccessLevel.SAMPLE,
        used_steps=2,
        max_steps=6,
        secret_box=secret_box,
        tenant_id=tenant_id,
        task_id=task_id,
    )
    assert encoded_down.effective_level == "sample"
    assert codebook_down.actual_data_scope_kind == "sample"
    assert any(ev.scope_kind == "sample" and len(ev.sample_rows) == 2 for ev in encoded_down.execution_evidence)
    assert codebook_down.tier_downgrade_limitation is not None
    assert "未外发任何行数据" not in codebook_down.tier_downgrade_limitation
    assert "降档至「样本」档仅发送有界脱敏样本切片" in codebook_down.tier_downgrade_limitation
    assert codebook_down.sample_limitation is not None
    assert "未外发任何行数据" not in codebook_down.sample_limitation
