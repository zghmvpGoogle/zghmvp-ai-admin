"""Q2-05 (#380) 单元测试：受控字面值筛选引擎校验、自然语言批准代号规划、反例拦截与外发零泄露。"""

from __future__ import annotations

import asyncio
from decimal import Decimal
from typing import Literal
from unittest.mock import AsyncMock
from uuid import uuid4

import polars as pl
import pytest
from pydantic import ValidationError
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart
from pydantic_ai.models import ModelRequestParameters
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.ai.analysis import AnalysisTurn, Catalog, detect_question_clarification, parse_question
from app.ai.gateway import GatewayModel, ResolvedModelTarget, ResolvedSceneRoute
from app.ai.prompts import get_prompt_version
from app.ai.proposal import ProposalBatch
from app.core.errors import AppError
from app.db.ai_enums import AiKeySource, AiProviderCode, AiScene
from app.engine.analytics.nodes import ConditionConfig, FilterNode
from app.engine.analytics.plan import Limits, State, step
from app.engine.analytics.sandbox import (
    DEPARTMENT_KEY,
    DEPARTMENT_MATCH,
    DEPARTMENT_NAME,
    ROW_DEPARTMENT,
    ScopeKind,
    View,
)
from app.modules.analysis.nl_planner import analyze_nl_proposal_question
from app.modules.analysis.proposal import ColumnBinding, Vocabulary, normalize
from app.modules.analysis.schemas import DraftContent, DraftNode, DraftPlan, ProposalBase
from tests.api.test_ai_chat_confirmations_and_retention_api import _make_streaming_model

LIMITS = Limits(5, 100, 1, 10.0, 10_000)


def _market_view(*, scope_kind: ScopeKind = "business_scope", person_related: bool = False) -> State:
    if person_related:
        frame = pl.DataFrame(
            {
                "emp_key": ["E1", "E2", "E3", "E4", "E5"],
                DEPARTMENT_KEY: ["d1"] * 5,
                DEPARTMENT_MATCH: ["销售部"] * 5,
                DEPARTMENT_NAME: ["销售部"] * 5,
                "score": [10.0, 20.0, 30.0, 40.0, 50.0],
            }
        )
        view = View(
            name="staff",
            frame=frame,
            measures=frozenset({"score"}),
            dimensions=(DEPARTMENT_NAME,),
            person_key="emp_key",
            scope_kind="department_domain",
        )
        return State(view)

    frame = pl.DataFrame(
        {
            "region": ["华东区", "华东区", "华南区"],
            "brand": ["品牌甲", "品牌乙", "品牌甲"],
            "price": [100.0, 600.0, 200.0],
            ROW_DEPARTMENT: ["scope:market"] * 3,
        }
    )
    view = View(
        name="market",
        frame=frame,
        measures=frozenset({"price"}),
        dimensions=("region", "brand"),
        person_key=None,
        department_identity=ROW_DEPARTMENT,
        authorized_departments=frozenset({"scope:market"}),
        scope_kind=scope_kind,
    )
    return State(view)


def test_q2_05_engine_literal_filter_scope_type_and_privacy_boundaries() -> None:
    """非涉人业务表与本地文件允许安全文本/数值字面值筛选；涉人、部门域、类型不符与 PII 常量仍严格拦截。"""
    # 1. 非涉人 business_scope 与 local_excel 支持安全文本字面值筛选（结构推导与执行态均通过）
    for scope_kind in ("business_scope", "local_excel"):
        state = _market_view(scope_kind=scope_kind)
        flt = FilterNode(
            id="f1",
            type="filter",
            config_version=1,
            config=ConditionConfig(column="region", op="eq", value="华东区"),
        )
        schema_out = step(flt, state, {}, LIMITS, schema_only=True)
        assert schema_out.view.frame.columns == state.view.frame.columns
        exec_out = step(flt, state, {}, LIMITS, schema_only=False)
        assert exec_out.view.frame["region"].to_list() == ["华东区", "华东区"]

        # 数值字面值筛选（price <= 500）
        num_flt = FilterNode(
            id="f2",
            type="filter",
            config_version=1,
            config=ConditionConfig(column="price", op="le", value=500),
        )
        num_out = step(num_flt, state, {}, LIMITS, schema_only=False)
        assert num_out.view.frame["price"].to_list() == [100.0, 200.0]

    # 2. 涉人数据严格禁止任何筛选（含字面值与参数）
    person_state = _market_view(person_related=True)
    with pytest.raises(ValueError, match="涉人数据不允许筛选"):
        step(
            FilterNode(
                id="fp",
                type="filter",
                config_version=1,
                config=ConditionConfig(column=DEPARTMENT_NAME, op="eq", value="销售部"),
            ),
            person_state,
            {},
            LIMITS,
            schema_only=True,
        )

    # 3. 内部部门域（department_domain）文本条件仍须使用运行时参数（零放宽）
    dept_state = _market_view(scope_kind="department_domain")
    with pytest.raises(ValueError, match="运行时参数"):
        step(
            FilterNode(
                id="fd",
                type="filter",
                config_version=1,
                config=ConditionConfig(column="region", op="eq", value="华东区"),
            ),
            dept_state,
            {},
            LIMITS,
            schema_only=True,
        )

    # 4. 字面值类型不匹配、长数字及 PII 常量在 schema_only 阶段即拦截
    biz_state = _market_view(scope_kind="business_scope")
    bad_configs = (
        ConditionConfig(column="price", op="gt", value="五百"),
        ConditionConfig(column="region", op="eq", value=123),
        ConditionConfig(column="price", op="gt", value=1_380_013_8000),
        ConditionConfig(column="region", op="eq", value="13800138000"),
        ConditionConfig(column="region", op="eq", value="user@example.com"),
        ConditionConfig(column="region", op="eq", value="bad\x00value"),
    )
    for cfg in bad_configs:
        with pytest.raises(ValueError, match=r"不匹配|运行时参数|个人信息常量|无效"):
            step(
                FilterNode(id="fbad", type="filter", config_version=1, config=cfg),
                biz_state,
                {},
                LIMITS,
                schema_only=True,
            )


def test_q2_05_proposal_batch_schema_supports_controlled_condition_dedup_org_match_and_blocks_raw_value() -> None:
    """ProposalBatch 放行受控 value_code / deduplicate / org_match，仍严禁自由字符串 value 或裸数值 number_value。"""
    # 自由字符串 value 与裸数值 number_value 均被 extra="forbid" 拒绝（文本与数值筛选常量一律走 V 代号）
    for bad_cfg in (
        {"type": "filter", "column": "F1", "op": "eq", "value": "secret"},
        {"type": "filter", "column": "F3", "op": "le", "number_value": 500},
        {"type": "filter", "column": "F1", "op": "eq", "parameter": "P1", "value_code": "V1"},
        {"type": "filter", "column": "F1", "op": "eq"},
    ):
        with pytest.raises(ValidationError):
            ProposalBatch.model_validate({"operations": [{"op": "add_node", "node": "N2", "config": bad_cfg}]})
    # 合法受控配置通过
    valid = ProposalBatch.model_validate(
        {
            "operations": [
                {
                    "op": "add_node",
                    "node": "N2",
                    "config": {"type": "filter", "column": "F1", "op": "eq", "value_code": "V1"},
                },
                {
                    "op": "add_node",
                    "node": "N3",
                    "config": {"type": "filter", "column": "F3", "op": "le", "value_code": "V2"},
                },
                {"op": "add_node", "node": "N4", "config": {"type": "deduplicate", "keys": ["F2"], "order_by": "F2"}},
                {
                    "op": "add_node",
                    "node": "N5",
                    "config": {"type": "org_match", "mode": "staff_code", "left_key": "F4"},
                },
            ]
        }
    )
    assert len(valid.operations) == 4


def _make_market_vocab(col_order: list[tuple[str, str, Literal["dimension", "measure"]]]) -> tuple[Catalog, Vocabulary]:
    ds_id = uuid4()
    cols_map: dict[str, str] = {"M1": "total"}
    bindings: dict[str, ColumnBinding] = {}
    cat_cols: dict[str, str] = {}
    for idx, (col, label, role) in enumerate(col_order, 1):
        ref = f"F{idx}"
        cols_map[ref] = col
        cols_map[f"D1.{ref}"] = col
        cat_cols[ref] = role
        b = ColumnBinding(
            code=f"D1.{ref}",
            short_code=ref,
            source_node_id="src",
            dataset_id=ds_id,
            source_kind="external",
            port="output",
            field_id=col,
            column=col,
            label=label,
            role=role,
        )
        bindings[ref] = b
        bindings[f"D1.{ref}"] = b
    catalog = Catalog.model_validate(
        {
            "datasets": ({"code": "D1", "columns": cat_cols, "protected": False, "roots": ("N1",)},),
            "types": (
                "dataset",
                "filter",
                "split",
                "deduplicate",
                "aggregate",
                "sort",
                "chart",
                "union",
                "join",
                "org_match",
            ),
            "nodes": {"N1": "dataset"},
            "edges": (),
        }
    )
    vocab = Vocabulary(
        columns=cols_map,
        parameters={},
        protected=False,
        department_ref=None,
        primary_protected=False,
        bindings=bindings,
        primary_source_nodes=("src",),
    )
    return catalog, vocab


def test_q2_05_nl_planner_column_order_invariance_and_counterexamples() -> None:
    """反例 3：交换 city 与 brand 列顺序不改变绑定的真实字段；反例 1/2/澄清严格生效。"""
    order_a: list[tuple[str, str, Literal["dimension", "measure"]]] = [
        ("collect_id", "采集编号", "dimension"),
        ("region", "区域", "dimension"),
        ("city", "城市", "dimension"),
        ("brand", "品牌", "dimension"),
        ("store", "门店", "dimension"),
        ("price", "价格", "measure"),
    ]
    order_b: list[tuple[str, str, Literal["dimension", "measure"]]] = [
        ("brand", "品牌", "dimension"),
        ("city", "城市", "dimension"),
        ("price", "价格", "measure"),
        ("store", "门店", "dimension"),
        ("region", "区域", "dimension"),
        ("collect_id", "采集编号", "dimension"),
    ]
    cat_a, voc_a = _make_market_vocab(order_a)
    cat_b, voc_b = _make_market_vocab(order_b)

    q_multi = "排除价格大于 500 的记录后按城市和品牌画柱状图"
    res_a = analyze_nl_proposal_question(q_multi, vocabulary=voc_a, catalog=cat_a)
    res_b = analyze_nl_proposal_question(q_multi, vocabulary=voc_b, catalog=cat_b)
    assert res_a.clarification is None
    assert res_a.hints is not None
    assert res_b.clarification is None
    assert res_b.hints is not None
    assert [voc_a.columns[g] for g in res_a.hints.group_by] == ["city", "brand"]
    assert [voc_b.columns[g] for g in res_b.hints.group_by] == ["city", "brand"]
    assert len(res_a.hints.filters) == 1
    assert voc_a.columns[res_a.hints.filters[0].column] == "price"
    assert res_a.hints.filters[0].op == "le"
    assert res_a.hints.filters[0].value_code == "V1"
    assert res_a.value_literals["V1"] == 500
    assert voc_b.columns[res_b.hints.filters[0].column] == "price"
    assert res_b.hints.filters[0].op == "le"
    assert res_b.hints.filters[0].value_code == "V1"
    assert res_b.value_literals["V1"] == 500
    assert res_a.hints.chart_type == "bar"
    assert res_b.hints.chart_type == "bar"

    # 「只看华东区按采集编号去重后统计各品牌平均价格并降序」
    q_chain = "只看华东区按采集编号去重后统计各品牌平均价格并降序"
    res_chain = analyze_nl_proposal_question(q_chain, vocabulary=voc_a, catalog=cat_a)
    assert res_chain.clarification is None
    assert res_chain.hints is not None
    assert voc_a.columns[res_chain.hints.filters[0].column] == "region"
    assert res_chain.hints.filters[0].op == "eq"
    assert res_chain.hints.filters[0].value_code == "V1"
    assert res_chain.value_literals["V1"] == "华东区"
    assert [voc_a.columns[k] for k in res_chain.hints.dedup_keys] == ["collect_id"]
    assert [voc_a.columns[g] for g in res_chain.hints.group_by] == ["brand"]
    assert res_chain.hints.agg_op == "avg"
    assert res_chain.hints.measure is not None
    assert voc_a.columns[res_chain.hints.measure] == "price"
    assert res_chain.hints.sort_descending is True

    # 「对比门店甲和门店乙的均价」
    q_cmp = "对比门店甲和门店乙的均价"
    res_cmp = analyze_nl_proposal_question(q_cmp, vocabulary=voc_a, catalog=cat_a)
    assert res_cmp.clarification is None
    assert res_cmp.hints is not None
    assert res_cmp.hints.filter_combine == "union"
    assert len(res_cmp.hints.filters) == 2
    assert {res_cmp.value_literals[f.value_code] for f in res_cmp.hints.filters if f.value_code} == {"门店甲", "门店乙"}
    assert [voc_a.columns[g] for g in res_cmp.hints.group_by] == ["store"]
    assert res_cmp.hints.agg_op == "avg"

    # 带条件的覆盖率缺分母依然触发澄清
    clar_cov = detect_question_clarification("只看华东区计算门店覆盖率")
    assert clar_cov is not None
    assert clar_cov.reason_code == "missing_denominator"

    # 反例：含未解析筛选/对比子句严禁静默丢弃（必须澄清，绝不静默产出无筛选提案）
    for unresolved_filter_q in (
        "只看华东区并筛选未知条件按品牌统计平均价格",
        "对比未知甲和未知乙的均价",
        "筛选品牌包含甲按品牌统计平均价格",
    ):
        res_unres = analyze_nl_proposal_question(unresolved_filter_q, vocabulary=voc_a, catalog=cat_a)
        assert res_unres.hints is None, unresolved_filter_q
        assert res_unres.clarification is not None, unresolved_filter_q
        assert res_unres.clarification.reason_code == "unresolved_field"

    # 反例 2：注入/越权代码指令与 PII 常量直接 422 拒绝
    for bad_q in (
        "只看华东区; DROP TABLE market_quotes --",
        "排除价格大于 500 后执行 __import__('os').system('id')",
        "只看区域等于 13800138000 统计各品牌均价",
        "只看区域等于 admin@corp.com 统计各品牌均价",
        "按姓名匹配员工并统计均价",
    ):
        with pytest.raises(AppError):
            analyze_nl_proposal_question(bad_q, vocabulary=voc_a, catalog=cat_a)

    # 既有只读无上下文 parse_question 安全网保持不变
    for legacy_rejected in ("查看E07人数", "张明的部门", "执行 SQL", "只看销售部的汇总结果"):
        with pytest.raises(AppError):
            parse_question(legacy_rejected)


def test_q2_05_nl_proposal_gateway_egress_never_leaks_columns_or_literals_and_requires_v5() -> None:
    """捕获网关实际下发报文：零真实列名、零字面值（华东区）、零原始问句外发，且校验 v5 提示词版本。"""
    order_a: list[tuple[str, str, Literal["dimension", "measure"]]] = [
        ("collect_id", "采集编号", "dimension"),
        ("region", "区域", "dimension"),
        ("brand", "品牌", "dimension"),
        ("price", "价格", "measure"),
    ]
    catalog, vocab = _make_market_vocab(order_a)
    plan_res = analyze_nl_proposal_question(
        "只看华东区且排除价格大于 500 按采集编号去重后统计各品牌平均价格并降序",
        vocabulary=vocab,
        catalog=catalog,
    )
    assert plan_res.hints is not None
    assert "V1" in plan_res.value_literals
    assert "V2" in plan_res.value_literals
    assert 500 in plan_res.value_literals.values()
    assert "华东区" in plan_res.value_literals.values()

    turn = AnalysisTurn(
        "nl_proposal",
        catalog,
        None,
        AsyncMock(),
        retry_limit=1,
        nl_hints=plan_res.hints,
    )
    # v4 路由调用 nl_proposal 必须 Fail-Fast 报 ai_prompt_version_incompatible
    with pytest.raises(AppError, match="v5"):
        turn.assemble("v4")

    # v5 路由经 GatewayModel（含主 429 切备）发出的报文绝不含真实列名、字面值与原文
    observed: list[tuple[str, str, str]] = []

    def target(name: str) -> ResolvedModelTarget:
        return ResolvedModelTarget(
            model_id=uuid4(),
            provider_code=AiProviderCode.DEEPSEEK,
            model_name=name,
            base_url="https://api.deepseek.com",
            api_key="mock",
            input_price_per_million=Decimal(1),
            output_price_per_million=Decimal(1),
        )

    def build(model: ResolvedModelTarget, _timeout: float) -> tuple[FunctionModel, None]:
        def record(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            sys_text = ""
            user_text = ""
            for m in messages:
                for p in m.parts:
                    if p.part_kind == "system-prompt" and isinstance(p.content, str):
                        sys_text += p.content
                    elif p.part_kind == "user-prompt" and isinstance(p.content, str):
                        user_text += p.content
            observed.append((sys_text, user_text, repr(info.function_tools)))
            if model.model_name == "primary":
                raise ModelHTTPError(status_code=429, model_name=model.model_name)
            return ModelResponse(parts=[TextPart("nl_proposal")])

        return _make_streaming_model(record), None

    gateway = GatewayModel(
        route=ResolvedSceneRoute(
            scene=AiScene.ANALYSIS_CHAT,
            key_source=AiKeySource.PLATFORM,
            prompt_version="v5",
            primary=target("primary"),
            backup=target("backup"),
            monthly_token_quota=100_000,
            requests_per_user_per_minute=10,
            model_timeout_seconds=30,
        ),
        platform_session_factory=async_sessionmaker(),
        tenant_id=uuid4(),
        account_id=uuid4(),
        employee_id=uuid4(),
        run_id=uuid4(),
        inner_model_builder=build,
    )
    gateway.analysis = turn
    gateway._reserve_quota_if_platform = AsyncMock(return_value=uuid4())
    gateway._finalize_call = AsyncMock()

    asyncio.run(gateway.request([], None, ModelRequestParameters()))
    assert len(observed) == 2
    assert observed[0][0].startswith(get_prompt_version(AiScene.ANALYSIS_CHAT, "v5").instructions)
    assert "V1" in observed[0][1]
    assert "V2" in observed[0][1]
    # 文本常量「华东区」与数值常量「500」均经 V 代号隔离，实际请求体绝不含任何原始常量与列名
    wire_text = repr(observed)
    for secret in ("华东区", "500", "collect_id", "采集编号", "region", "brand", "price", "只看华东区", "employee_no"):
        assert secret not in wire_text


def test_q2_05_check_nl_proposal_enforces_topology_order_ports_sort_field_and_no_extra_actions() -> None:
    """反例测试：防孤立筛选、绕过去重、双值 union 未合并两支、错误字段同方向排序、额外未请求动作。"""
    order_a: list[tuple[str, str, Literal["dimension", "measure"]]] = [
        ("collect_id", "采集编号", "dimension"),
        ("region", "区域", "dimension"),
        ("brand", "品牌", "dimension"),
        ("store", "门店", "dimension"),
        ("price", "价格", "measure"),
    ]
    catalog, vocab = _make_market_vocab(order_a)
    ds_id = next(b.dataset_id for b in vocab.bindings.values() if b.dataset_id is not None)
    base = ProposalBase(
        turn_id=uuid4(),
        workspace_id=uuid4(),
        revision=uuid4(),
        dataset_id=ds_id,
        anchor="src",
        anchor_port="output",
        draft=DraftContent(
            dataset_versions={ds_id: 1},
            definition=DraftPlan(
                schema_version=2,
                nodes=[DraftNode(id="src", type="dataset", config_version=1, config={"dataset_id": str(ds_id)})],
                edges=[],
            ),
        ),
    )

    # 1. 多步链路：只看华东区按采集编号去重后统计各品牌平均价格并降序
    res = analyze_nl_proposal_question(
        "只看华东区按采集编号去重后统计各品牌平均价格并降序",
        vocabulary=vocab,
        catalog=catalog,
    )
    assert res.hints is not None
    # F1=collect_id, F2=region, F3=brand, F4=store, F5=price
    f_collect = vocab.bindings["F1"].short_code
    f_region = vocab.bindings["F2"].short_code
    f_brand = vocab.bindings["F3"].short_code
    f_price = vocab.bindings["F5"].short_code
    assert (f_collect, f_region, f_brand, f_price) == ("F1", "F2", "F3", "F5")

    valid_ops = [
        {"op": "add_node", "node": "N2", "config": {"type": "filter", "column": "F2", "op": "eq", "value_code": "V1"}},
        {"op": "add_edge", "source": "N1", "target": "N2"},
        {"op": "add_node", "node": "N3", "config": {"type": "deduplicate", "keys": ["F1"], "order_by": "F1"}},
        {"op": "add_edge", "source": "N2", "target": "N3"},
        {
            "op": "add_node",
            "node": "N4",
            "config": {"type": "aggregate", "groups": ["F3"], "operation": "avg", "column": "F5"},
        },
        {"op": "add_edge", "source": "N3", "target": "N4"},
        {"op": "add_node", "node": "N5", "config": {"type": "sort", "column": "M1", "descending": True}},
        {"op": "add_edge", "source": "N4", "target": "N5"},
    ]
    ok_changes = normalize(
        base,
        ProposalBatch.model_validate({"operations": valid_ops}),
        vocab,
        branch=False,
        intent="nl_proposal",
        nl_hints=res.hints,
        value_literals=res.value_literals,
    )
    assert len(ok_changes) == 8

    # 反例 A：孤立筛选（N1 -> N3 去重绕过 N2 筛选）
    isolated_filter_ops = [
        *valid_ops[:3],
        {"op": "add_edge", "source": "N1", "target": "N3"},
        *valid_ops[4:],
    ]
    with pytest.raises(ValueError, match=r"去重|筛选"):
        normalize(
            base,
            ProposalBatch.model_validate({"operations": isolated_filter_ops}),
            vocab,
            branch=False,
            intent="nl_proposal",
            nl_hints=res.hints,
            value_literals=res.value_literals,
        )

    # 反例 B：绕过去重后汇总（N2 筛选直接连 N4 汇总，N3 去重挂空分支）
    bypass_dedup_ops = [
        *valid_ops[:5],
        {"op": "add_edge", "source": "N2", "target": "N4"},
        *valid_ops[6:],
    ]
    with pytest.raises(ValueError, match=r"绕过|前置"):
        normalize(
            base,
            ProposalBatch.model_validate({"operations": bypass_dedup_ops}),
            vocab,
            branch=False,
            intent="nl_proposal",
            nl_hints=res.hints,
            value_literals=res.value_literals,
        )

    # 反例 C：错误字段同方向排序（要求按 M1 降序，模型改为按 F3 降序）
    wrong_sort_col_ops = [
        *valid_ops[:6],
        {"op": "add_node", "node": "N5", "config": {"type": "sort", "column": "F3", "descending": True}},
        valid_ops[7],
    ]
    with pytest.raises(ValueError, match="排序字段"):
        normalize(
            base,
            ProposalBatch.model_validate({"operations": wrong_sort_col_ops}),
            vocab,
            branch=False,
            intent="nl_proposal",
            nl_hints=res.hints,
            value_literals=res.value_literals,
        )

    # 反例 D：额外未请求动作（未请求 output 却擅自追加 output 节点与边）
    extra_output_ops = [
        *valid_ops,
        {"op": "add_node", "node": "N6", "config": {"type": "output", "display": "table"}},
        {"op": "add_edge", "source": "N5", "target": "N6"},
    ]
    with pytest.raises(ValueError, match="未请求输出节点"):
        normalize(
            base,
            ProposalBatch.model_validate({"operations": extra_output_ops}),
            vocab,
            branch=False,
            intent="nl_proposal",
            nl_hints=res.hints,
            value_literals=res.value_literals,
        )

    # 反例 E：双值对比 union 未合并两支（union 只接一支 N2 与原源 N1，遗漏 N3 筛选分支）
    cmp_res = analyze_nl_proposal_question("对比门店甲和门店乙的均价", vocabulary=vocab, catalog=catalog)
    assert cmp_res.hints is not None
    bad_union_ops = [
        {"op": "add_node", "node": "N2", "config": {"type": "filter", "column": "F4", "op": "eq", "value_code": "V1"}},
        {"op": "add_edge", "source": "N1", "target": "N2"},
        {"op": "add_node", "node": "N3", "config": {"type": "filter", "column": "F4", "op": "eq", "value_code": "V2"}},
        {"op": "add_edge", "source": "N1", "target": "N3"},
        {"op": "add_node", "node": "N4", "config": {"type": "union"}},
        {"op": "add_edge", "source": "N2", "target": "N4", "target_port": "main", "ordinal": 0},
        {"op": "add_edge", "source": "N1", "target": "N4", "target_port": "main", "ordinal": 1},
        {
            "op": "add_node",
            "node": "N5",
            "config": {"type": "aggregate", "groups": ["F4"], "operation": "avg", "column": "F5"},
        },
        {"op": "add_edge", "source": "N4", "target": "N5"},
    ]
    with pytest.raises(ValueError, match="精确合并全部筛选分支"):
        normalize(
            base,
            ProposalBatch.model_validate({"operations": bad_union_ops}),
            vocab,
            branch=False,
            intent="nl_proposal",
            nl_hints=cmp_res.hints,
            value_literals=cmp_res.value_literals,
        )


def test_q2_05_disjunctive_or_conditions_never_silently_and() -> None:
    """含或/或者/OR 的多显式条件绝不可静默按 and 处理：严格互斥同列或走 union，重叠/混用/歧义一律澄清。"""
    order: list[tuple[str, str, Literal["dimension", "measure"]]] = [
        ("collect_id", "采集编号", "dimension"),
        ("region", "区域", "dimension"),
        ("brand", "品牌", "dimension"),
        ("store", "门店", "dimension"),
        ("price", "价格", "measure"),
    ]
    catalog, vocab = _make_market_vocab(order)

    # 1. 严格互斥的同列 OR 条件：必须编译为 filter_combine="union"，绝不可静默按 and 过滤为空
    for q in (
        "price > 500 或 price < 100 按品牌统计数量",
        "价格大于 500 或者 价格小于 100 按品牌统计数量",
        "price > 500 OR price < 100 按品牌统计数量",
        "price >= 500 或 price < 500 按品牌统计数量",
    ):
        res = analyze_nl_proposal_question(q, vocabulary=vocab, catalog=catalog)
        assert res.clarification is None, (q, res.clarification)
        assert res.hints is not None, q
        assert res.hints.filter_combine == "union", q
        assert len(res.hints.filters) == 2, q
        assert [vocab.columns[f.column] for f in res.hints.filters] == ["price", "price"], q
        assert [vocab.columns[g] for g in res.hints.group_by] == ["brand"], q
        assert res.hints.agg_op == "count", q

    res_region_or = analyze_nl_proposal_question(
        "region = 华东区 或 region = 华南区 按品牌统计数量",
        vocabulary=vocab,
        catalog=catalog,
    )
    assert res_region_or.clarification is None
    assert res_region_or.hints is not None
    assert res_region_or.hints.filter_combine == "union"
    assert set(res_region_or.value_literals.values()) == {"华东区", "华南区"}

    # 2. 可能重叠（union 会重复计数）、跨列、混用且/或、否定或、未展开简洁或：必须澄清，绝不静默按 and
    for q_ambig in (
        "price > 100 或 price < 500 按品牌统计数量",
        "price >= 500 或 price <= 500 按品牌统计数量",
        "region = 华东区 或 price > 500 按品牌统计数量",
        "region = 华东区 且 price > 500 或 price < 100 按品牌统计数量",
        "排除价格大于 500 或 价格小于 100 按品牌统计数量",
        "只看华东区或华南区按品牌统计数量",
        "price != 20 或 price < 100 按品牌统计数量",
        "price = 20 或 price = 20 按品牌统计数量",
    ):
        res_ambig = analyze_nl_proposal_question(q_ambig, vocabulary=vocab, catalog=catalog)
        assert res_ambig.hints is None, (q_ambig, res_ambig.hints)
        assert res_ambig.clarification is not None, q_ambig
        assert res_ambig.clarification.reason_code == "ambiguous_filter_logic", (
            q_ambig,
            res_ambig.clarification.reason_code,
        )


def test_q2_05_numeric_literals_with_units_or_percent_clarify() -> None:
    """带量纲/比例单位的数值（如 5万元、5%、5万、5个百分点、5元）绝不可剥离单位当 5，缺单位口径须澄清。"""
    order: list[tuple[str, str, Literal["dimension", "measure"]]] = [
        ("region", "区域", "dimension"),
        ("brand", "品牌", "dimension"),
        ("price", "价格", "measure"),
        ("sales", "销售额", "measure"),
    ]
    catalog, vocab = _make_market_vocab(order)

    for q_unit in (
        "价格大于 5万元 按品牌统计数量",
        "price > 5万元 按品牌统计数量",
        "价格大于 5 万元 按品牌统计数量",
        "销售额超过 5万 按品牌统计数量",
        "价格大于 5% 按品牌统计数量",
        "price > 5％ 按品牌统计数量",
        "价格大于 5 % 按品牌统计数量",
        "价格大于 5个百分点 按品牌统计数量",
        "价格大于 5元 按品牌统计数量",
        "价格大于 5元/件 按品牌统计数量",
        "价格大于 5k 按品牌统计数量",
        "只看价格等于 5万元 按品牌统计数量",
    ):
        res = analyze_nl_proposal_question(q_unit, vocabulary=vocab, catalog=catalog)
        assert res.hints is None, (q_unit, res.hints, res.value_literals)
        assert res.value_literals == {}, (q_unit, res.value_literals)
        assert res.clarification is not None, q_unit
        assert res.clarification.reason_code == "missing_numeric_unit", (q_unit, res.clarification.reason_code)

    # 无量纲裸数值仍正常解析为 V 代号（如 500、100.5）
    res_plain = analyze_nl_proposal_question("价格大于 500 按品牌统计数量", vocabulary=vocab, catalog=catalog)
    assert res_plain.clarification is None
    assert res_plain.hints is not None
    assert res_plain.value_literals == {"V1": 500}

    # 安全优先级：疑似 PII 长数字即使带单位也必须 422 拦截，不可降级为澄清；纯非法非数字文本亦 422
    with pytest.raises(AppError, match="个人信息常量"):
        analyze_nl_proposal_question("价格大于 13800138000元 按品牌统计数量", vocabulary=vocab, catalog=catalog)
    with pytest.raises(AppError, match="合法数字"):
        analyze_nl_proposal_question("价格大于 abc 按品牌统计数量", vocabulary=vocab, catalog=catalog)


def test_q2_05_dedup_keep_extreme_binds_real_order_col_or_clarifies() -> None:
    """阻塞 #1 回归：去重保留最新/最早/最大/最小时必须绑定真实排序列，绝不可用去重键自身；缺失或歧义须澄清。"""
    # 1. 无时间列时，「按采集编号去重保留最新/最早」绝不可回落为 collect_id，必须澄清
    no_time_order: list[tuple[str, str, Literal["dimension", "measure"]]] = [
        ("collect_id", "采集编号", "dimension"),
        ("region", "区域", "dimension"),
        ("brand", "品牌", "dimension"),
        ("price", "价格", "measure"),
        ("sales", "销售额", "measure"),
    ]
    cat_no_time, voc_no_time = _make_market_vocab(no_time_order)
    for q in ("按采集编号去重保留最新按品牌统计数量", "按采集编号去重保留最早按品牌统计数量"):
        res = analyze_nl_proposal_question(q, vocabulary=voc_no_time, catalog=cat_no_time)
        assert res.hints is None, (q, res.hints)
        assert res.clarification is not None, q
        assert res.clarification.reason_code == "missing_time_window", (q, res.clarification)

    # 2. 多度量列（price + sales）未指明排序列时，「保留最大/最小/最高/最低」必须澄清，绝不可用 collect_id
    for q in (
        "按采集编号去重保留最大按品牌统计数量",
        "按采集编号去重保留最高按品牌统计数量",
        "按采集编号去重保留最小按品牌统计数量",
        "按采集编号去重保留最低按品牌统计数量",
    ):
        res_m = analyze_nl_proposal_question(q, vocabulary=voc_no_time, catalog=cat_no_time)
        assert res_m.hints is None, (q, res_m.hints)
        assert res_m.clarification is not None, q
        assert res_m.clarification.reason_code == "ambiguous_field", (q, res_m.clarification)

    # 3. 显式指定排序列（如「保留价格最高」/「按价格保留最低」）应精确绑定到 price 而非 collect_id
    res_max_price = analyze_nl_proposal_question(
        "按采集编号去重并保留价格最高的一条后按品牌统计数量",
        vocabulary=voc_no_time,
        catalog=cat_no_time,
    )
    assert res_max_price.clarification is None
    assert res_max_price.hints is not None
    assert voc_no_time.columns[res_max_price.hints.dedup_keys[0]] == "collect_id"
    assert res_max_price.hints.dedup_order_by is not None
    assert voc_no_time.columns[res_max_price.hints.dedup_order_by] == "price"
    assert res_max_price.hints.dedup_descending is True

    # 4. 显式企图按去重键自身保留最大/最新 -> 同一键下值恒等，必须澄清
    res_self = analyze_nl_proposal_question(
        "按采集编号去重按采集编号保留最大按品牌统计数量",
        vocabulary=voc_no_time,
        catalog=cat_no_time,
    )
    assert res_self.hints is None
    assert res_self.clarification is not None
    assert res_self.clarification.reason_code == "ambiguous_field"

    # 5. 单一时间列（collect_time）时，「保留最新/最早」自动绑定该真实时间列；多时间列时澄清，显式指定时精准绑定
    one_time_order: list[tuple[str, str, Literal["dimension", "measure"]]] = [
        ("collect_id", "采集编号", "dimension"),
        ("collect_time", "采集时间", "dimension"),
        ("brand", "品牌", "dimension"),
        ("price", "价格", "measure"),
    ]
    cat_1t, voc_1t = _make_market_vocab(one_time_order)
    res_latest = analyze_nl_proposal_question(
        "按采集编号去重保留最新按品牌统计平均价格",
        vocabulary=voc_1t,
        catalog=cat_1t,
    )
    assert res_latest.clarification is None
    assert res_latest.hints is not None
    assert res_latest.hints.dedup_order_by is not None
    assert voc_1t.columns[res_latest.hints.dedup_order_by] == "collect_time"
    assert res_latest.hints.dedup_descending is True

    res_earliest = analyze_nl_proposal_question(
        "按采集编号去重保留最早按品牌统计平均价格",
        vocabulary=voc_1t,
        catalog=cat_1t,
    )
    assert res_earliest.clarification is None
    assert res_earliest.hints is not None
    assert res_earliest.hints.dedup_order_by is not None
    assert voc_1t.columns[res_earliest.hints.dedup_order_by] == "collect_time"
    assert res_earliest.hints.dedup_descending is False

    two_time_order: list[tuple[str, str, Literal["dimension", "measure"]]] = [
        ("collect_id", "采集编号", "dimension"),
        ("collect_time", "采集时间", "dimension"),
        ("updated_at", "更新时间", "dimension"),
        ("brand", "品牌", "dimension"),
        ("price", "价格", "measure"),
    ]
    cat_2t, voc_2t = _make_market_vocab(two_time_order)
    res_2t_ambig = analyze_nl_proposal_question(
        "按采集编号去重保留最新按品牌统计数量",
        vocabulary=voc_2t,
        catalog=cat_2t,
    )
    assert res_2t_ambig.hints is None
    assert res_2t_ambig.clarification is not None
    assert res_2t_ambig.clarification.reason_code == "ambiguous_field"

    res_2t_explicit = analyze_nl_proposal_question(
        "按采集编号去重并按更新时间保留最新后按品牌统计数量",
        vocabulary=voc_2t,
        catalog=cat_2t,
    )
    assert res_2t_explicit.clarification is None
    assert res_2t_explicit.hints is not None
    assert res_2t_explicit.hints.dedup_order_by is not None
    assert voc_2t.columns[res_2t_explicit.hints.dedup_order_by] == "updated_at"
    assert res_2t_explicit.hints.dedup_descending is True

    # 6. 含 date/time/day 子串的非时间列（candidate_id、validate_flag、mandate_no 等）绝不可误判为时间列
    false_time_order: list[tuple[str, str, Literal["dimension", "measure"]]] = [
        ("collect_id", "采集编号", "dimension"),
        ("candidate_id", "候选编号", "dimension"),
        ("validate_flag", "校验标志", "dimension"),
        ("mandate_no", "委托单号", "dimension"),
        ("time_zone", "时区", "dimension"),
        ("day_count", "天数", "dimension"),
        ("brand", "品牌", "dimension"),
        ("price", "价格", "measure"),
    ]
    cat_ft, voc_ft = _make_market_vocab(false_time_order)
    for q_ft in (
        "按采集编号去重保留最新按品牌统计数量",
        "按采集编号去重保留最早按品牌统计数量",
        "按月趋势对比价格",
    ):
        res_ft = analyze_nl_proposal_question(q_ft, vocabulary=voc_ft, catalog=cat_ft)
        assert res_ft.hints is None, (q_ft, res_ft.hints)
        assert res_ft.clarification is not None, q_ft
        assert res_ft.clarification.reason_code == "missing_time_window", (q_ft, res_ft.clarification)


def test_q2_05_dedup_filter_explicit_order_and_interleaved_clarification() -> None:
    """阻塞 #2 回归：「先去重再筛选」必须保持真实阶段顺序禁止倒置；交替筛选-去重-筛选无法表达时须澄清。"""
    order: list[tuple[str, str, Literal["dimension", "measure"]]] = [
        ("collect_id", "采集编号", "dimension"),
        ("region", "区域", "dimension"),
        ("brand", "品牌", "dimension"),
        ("price", "价格", "measure"),
    ]
    catalog, vocab = _make_market_vocab(order)
    ds_id = next(b.dataset_id for b in vocab.bindings.values() if b.dataset_id is not None)
    base = ProposalBase(
        dataset_id=ds_id,
        workspace_id=uuid4(),
        revision=uuid4(),
        turn_id=uuid4(),
        anchor="src",
        anchor_port="output",
        draft=DraftContent(
            dataset_versions={ds_id: 1},
            definition=DraftPlan(
                schema_version=2,
                nodes=[DraftNode(id="src", type="dataset", config_version=1, config={"dataset_id": str(ds_id)})],
                edges=[],
            ),
        ),
    )

    # 1. 先按采集编号去重，再只看华东区按品牌统计平均价格 -> dedup_before_filter=True
    q_dedup_first = "先按采集编号去重，再只看华东区按品牌统计平均价格"
    res_df = analyze_nl_proposal_question(q_dedup_first, vocabulary=vocab, catalog=catalog)
    assert res_df.clarification is None
    assert res_df.hints is not None
    assert res_df.hints.dedup_before_filter is True

    # 合法拓扑：src(N1) -> deduplicate(N2) -> filter(N3) -> aggregate(N4) 放行
    valid_df_ops = [
        {"op": "add_node", "node": "N2", "config": {"type": "deduplicate", "keys": ["F1"], "order_by": "F1"}},
        {"op": "add_edge", "source": "N1", "target": "N2"},
        {"op": "add_node", "node": "N3", "config": {"type": "filter", "column": "F2", "op": "eq", "value_code": "V1"}},
        {"op": "add_edge", "source": "N2", "target": "N3"},
        {
            "op": "add_node",
            "node": "N4",
            "config": {"type": "aggregate", "groups": ["F3"], "operation": "avg", "column": "F4"},
        },
        {"op": "add_edge", "source": "N3", "target": "N4"},
    ]
    changes_ok = normalize(
        base,
        ProposalBatch.model_validate({"operations": valid_df_ops}),
        vocab,
        branch=False,
        intent="nl_proposal",
        nl_hints=res_df.hints,
        value_literals=res_df.value_literals,
    )
    assert len(changes_ok) == 6

    # 倒置拓扑：src(N1) -> filter(N2) -> deduplicate(N3) -> aggregate(N4) 必须拒绝！
    inverted_ops = [
        {"op": "add_node", "node": "N2", "config": {"type": "filter", "column": "F2", "op": "eq", "value_code": "V1"}},
        {"op": "add_edge", "source": "N1", "target": "N2"},
        {"op": "add_node", "node": "N3", "config": {"type": "deduplicate", "keys": ["F1"], "order_by": "F1"}},
        {"op": "add_edge", "source": "N2", "target": "N3"},
        {
            "op": "add_node",
            "node": "N4",
            "config": {"type": "aggregate", "groups": ["F3"], "operation": "avg", "column": "F4"},
        },
        {"op": "add_edge", "source": "N3", "target": "N4"},
    ]
    with pytest.raises(ValueError, match=r"去重|筛选"):
        normalize(
            base,
            ProposalBatch.model_validate({"operations": inverted_ops}),
            vocab,
            branch=False,
            intent="nl_proposal",
            nl_hints=res_df.hints,
            value_literals=res_df.value_literals,
        )

    # 2. 交替顺序（筛选 -> 去重 -> 筛选）单次规划无法准确表达，必须零模型调用澄清
    res_interleaved = analyze_nl_proposal_question(
        "只看华东区后按采集编号去重再排除价格大于 500 按品牌统计平均价格",
        vocabulary=vocab,
        catalog=catalog,
    )
    assert res_interleaved.hints is None
    assert res_interleaved.clarification is not None
    assert res_interleaved.clarification.reason_code == "ambiguous_filter_logic"


def test_q2_05_multi_source_join_clarifies_ambiguous_right_and_enforces_exact_source_node() -> None:
    """阻塞 #3 回归：三张 Excel 表中 D2/D3 均有 store_id 时未指定须澄清；指定 D2 后将 D3 错接 right 必须拦截。"""
    nodes = [
        DraftNode(
            id="excel_1",
            type="excel",
            label="采价主表",
            config_version=1,
            config={"columns": {"store_id": "dimension", "brand": "dimension", "price": "measure"}},
        ),
        DraftNode(
            id="excel_2",
            type="excel",
            label="门店主表",
            config_version=1,
            config={"columns": {"store_id": "dimension", "city": "dimension"}},
        ),
        DraftNode(
            id="excel_3",
            type="excel",
            label="历史对照表",
            config_version=1,
            config={"columns": {"store_id": "dimension", "region": "dimension"}},
        ),
    ]
    columns_map: dict[str, str] = {
        "F1": "store_id",
        "F2": "brand",
        "F3": "price",
        "D1.F1": "store_id",
        "D1.F2": "brand",
        "D1.F3": "price",
        "D2.F1": "store_id",
        "D2.F2": "city",
        "D3.F1": "store_id",
        "D3.F2": "region",
    }

    def _b(code: str, short: str | None, nid: str, col: str, role: Literal["dimension", "measure"]) -> ColumnBinding:
        return ColumnBinding(
            code=code,
            short_code=short,
            source_node_id=nid,
            dataset_id=None,
            source_kind="excel",
            port="output",
            field_id=col,
            column=col,
            label=col,
            role=role,
        )

    b_d1_store = _b("D1.F1", "F1", "excel_1", "store_id", "dimension")
    b_d1_brand = _b("D1.F2", "F2", "excel_1", "brand", "dimension")
    b_d1_price = _b("D1.F3", "F3", "excel_1", "price", "measure")
    b_d2_store = _b("D2.F1", None, "excel_2", "store_id", "dimension")
    b_d2_city = _b("D2.F2", None, "excel_2", "city", "dimension")
    b_d3_store = _b("D3.F1", None, "excel_3", "store_id", "dimension")
    b_d3_region = _b("D3.F2", None, "excel_3", "region", "dimension")
    vocab = Vocabulary(
        columns=columns_map,
        parameters={},
        protected=False,
        department_ref=None,
        primary_protected=False,
        bindings={
            "F1": b_d1_store,
            "F2": b_d1_brand,
            "F3": b_d1_price,
            "D1.F1": b_d1_store,
            "D1.F2": b_d1_brand,
            "D1.F3": b_d1_price,
            "D2.F1": b_d2_store,
            "D2.F2": b_d2_city,
            "D3.F1": b_d3_store,
            "D3.F2": b_d3_region,
        },
        primary_source_nodes=("excel_1",),
        source_labels={"D1": "采价主表", "D2": "门店主表", "D3": "历史对照表"},
    )
    catalog = Catalog.model_validate(
        {
            "datasets": (
                {
                    "code": "D1",
                    "columns": {"F1": "dimension", "F2": "dimension", "F3": "measure"},
                    "protected": False,
                    "roots": ("N1",),
                },
                {
                    "code": "D2",
                    "columns": {"F1": "dimension", "F2": "dimension"},
                    "protected": False,
                    "roots": ("N2",),
                },
                {
                    "code": "D3",
                    "columns": {"F1": "dimension", "F2": "dimension"},
                    "protected": False,
                    "roots": ("N3",),
                },
            ),
            "types": ("excel", "join", "aggregate"),
            "nodes": {"N1": "excel", "N2": "excel", "N3": "excel"},
            "edges": (),
        }
    )
    base = ProposalBase(
        dataset_id=None,
        source_node_id="excel_1",
        workspace_id=uuid4(),
        revision=uuid4(),
        turn_id=uuid4(),
        anchor="excel_1",
        anchor_port="output",
        draft=DraftContent(
            dataset_versions={},
            definition=DraftPlan(schema_version=2, nodes=nodes, edges=[]),
        ),
    )

    # 1. 三张 Excel 表中 D2 与 D3 均有 store_id，用户未指定或同时提及两张右表时必须澄清（绝不默选 D2 或长名表）
    for q_ambig in (
        "按 store_id 左关联两张表按 brand 统计数量",
        "按 store_id 左关联门店主表和历史对照表按 brand 统计数量",
    ):
        res_ambig = analyze_nl_proposal_question(q_ambig, vocabulary=vocab, catalog=catalog)
        assert res_ambig.hints is None, (q_ambig, res_ambig.hints)
        assert res_ambig.clarification is not None, q_ambig
        assert res_ambig.clarification.reason_code == "missing_join_key", (q_ambig, res_ambig.clarification)

    # 2. 用户显式指定右表「门店主表」(D2) 后解析为 D2.F1
    res_d2 = analyze_nl_proposal_question(
        "按 store_id 左关联门店主表按 brand 统计数量",
        vocabulary=vocab,
        catalog=catalog,
    )
    assert res_d2.clarification is None
    assert res_d2.hints is not None
    assert res_d2.hints.join is not None
    assert res_d2.hints.join.left_key == "D1.F1"
    assert res_d2.hints.join.right_key == "D2.F1"

    # 3. 拓扑反例：模型用 D2.F1 字段代号却把 N3(excel_3 / D3) 接到 join.right -> 必须拦截！
    wrong_right_source_ops = [
        {
            "op": "add_node",
            "node": "N4",
            "config": {"type": "join", "left_key": "D1.F1", "right_key": "D2.F1", "how": "left"},
        },
        {"op": "add_edge", "source": "N1", "target": "N4", "target_port": "left"},
        {"op": "add_edge", "source": "N3", "target": "N4", "target_port": "right"},
        {"op": "add_node", "node": "N5", "config": {"type": "aggregate", "groups": ["F2"], "operation": "count"}},
        {"op": "add_edge", "source": "N4", "target": "N5"},
    ]
    with pytest.raises(ValueError, match=r"右输入端口|所属来源"):
        normalize(
            base,
            ProposalBatch.model_validate({"operations": wrong_right_source_ops}),
            vocab,
            branch=False,
            intent="nl_proposal",
            nl_hints=res_d2.hints,
            value_literals=res_d2.value_literals,
        )

    # 4. 正确连接 N2(excel_2 / D2) 到 join.right 放行
    correct_right_source_ops = [
        wrong_right_source_ops[0],
        wrong_right_source_ops[1],
        {"op": "add_edge", "source": "N2", "target": "N4", "target_port": "right"},
        wrong_right_source_ops[3],
        wrong_right_source_ops[4],
    ]
    ok_join = normalize(
        base,
        ProposalBatch.model_validate({"operations": correct_right_source_ops}),
        vocab,
        branch=False,
        intent="nl_proposal",
        nl_hints=res_d2.hints,
        value_literals=res_d2.value_literals,
    )
    assert len(ok_join) == 5

    # 5. 明确要求关联 D3（或「历史对照表」），但仅 D2 有 store_id、D3 无 store_id 时绝不可静默换到 D2，必须澄清
    b_d3_only_region = _b("D3.F1", None, "excel_3", "region", "dimension")
    vocab_d3_no_key = Vocabulary(
        columns={
            "F1": "store_id",
            "F2": "brand",
            "F3": "price",
            "D1.F1": "store_id",
            "D1.F2": "brand",
            "D1.F3": "price",
            "D2.F1": "store_id",
            "D2.F2": "city",
            "D3.F1": "region",
        },
        parameters={},
        protected=False,
        department_ref=None,
        primary_protected=False,
        bindings={
            "F1": b_d1_store,
            "F2": b_d1_brand,
            "F3": b_d1_price,
            "D1.F1": b_d1_store,
            "D1.F2": b_d1_brand,
            "D1.F3": b_d1_price,
            "D2.F1": b_d2_store,
            "D2.F2": b_d2_city,
            "D3.F1": b_d3_only_region,
        },
        primary_source_nodes=("excel_1",),
        source_labels={"D1": "采价主表", "D2": "门店主表", "D3": "历史对照表"},
    )
    catalog_d3_no_key = Catalog.model_validate(
        {
            "datasets": (
                {
                    "code": "D1",
                    "columns": {"F1": "dimension", "F2": "dimension", "F3": "measure"},
                    "protected": False,
                    "roots": ("N1",),
                },
                {
                    "code": "D2",
                    "columns": {"F1": "dimension", "F2": "dimension"},
                    "protected": False,
                    "roots": ("N2",),
                },
                {
                    "code": "D3",
                    "columns": {"F1": "dimension"},
                    "protected": False,
                    "roots": ("N3",),
                },
            ),
            "types": ("excel", "join", "aggregate"),
            "nodes": {"N1": "excel", "N2": "excel", "N3": "excel"},
            "edges": (),
        }
    )
    for q_miss_right, expected_code in (
        ("按 store_id 左关联 D3 按 brand 统计数量", "unresolved_field"),
        ("按 store_id 左关联历史对照表按 brand 统计数量", "unresolved_field"),
        ("按 store_id 左关联 D4 按 brand 统计数量", "missing_join_key"),
        ("按 store_id 左关联 D10 按 brand 统计数量", "missing_join_key"),
    ):
        res_miss = analyze_nl_proposal_question(q_miss_right, vocabulary=vocab_d3_no_key, catalog=catalog_d3_no_key)
        assert res_miss.hints is None, (q_miss_right, res_miss.hints)
        assert res_miss.clarification is not None, q_miss_right
        assert res_miss.clarification.reason_code == expected_code, (q_miss_right, res_miss.clarification)

    # 6. 合法提及主表 D1 不得误判为未知辅助表；点名 D10 即使仅两张表也不得回落到 D2
    vocab_two_tables = Vocabulary(
        columns={
            "F1": "store_id",
            "F2": "brand",
            "F3": "price",
            "D1.F1": "store_id",
            "D1.F2": "brand",
            "D1.F3": "price",
            "D2.F1": "store_id",
            "D2.F2": "city",
        },
        parameters={},
        protected=False,
        department_ref=None,
        primary_protected=False,
        bindings={
            "F1": b_d1_store,
            "F2": b_d1_brand,
            "F3": b_d1_price,
            "D1.F1": b_d1_store,
            "D1.F2": b_d1_brand,
            "D1.F3": b_d1_price,
            "D2.F1": b_d2_store,
            "D2.F2": b_d2_city,
        },
        primary_source_nodes=("excel_1",),
        source_labels={"D1": "采价主表", "D2": "门店主表"},
    )
    catalog_two_tables = Catalog.model_validate(
        {
            "datasets": (
                {
                    "code": "D1",
                    "columns": {"F1": "dimension", "F2": "dimension", "F3": "measure"},
                    "protected": False,
                    "roots": ("N1",),
                },
                {
                    "code": "D2",
                    "columns": {"F1": "dimension", "F2": "dimension"},
                    "protected": False,
                    "roots": ("N2",),
                },
            ),
            "types": ("excel", "join", "aggregate"),
            "nodes": {"N1": "excel", "N2": "excel"},
            "edges": (),
        }
    )
    res_d10_two = analyze_nl_proposal_question(
        "按 store_id 左关联 D10 按 brand 统计数量",
        vocabulary=vocab_two_tables,
        catalog=catalog_two_tables,
    )
    assert res_d10_two.hints is None
    assert res_d10_two.clarification is not None
    assert res_d10_two.clarification.reason_code == "missing_join_key"

    res_d1_d2 = analyze_nl_proposal_question(
        "把 D1 按 store_id 左关联 D2 按 brand 统计数量",
        vocabulary=vocab_two_tables,
        catalog=catalog_two_tables,
    )
    assert res_d1_d2.clarification is None
    assert res_d1_d2.hints is not None
    assert res_d1_d2.hints.join is not None
    assert res_d1_d2.hints.join.left_key == "D1.F1"
    assert res_d1_d2.hints.join.right_key == "D2.F1"
