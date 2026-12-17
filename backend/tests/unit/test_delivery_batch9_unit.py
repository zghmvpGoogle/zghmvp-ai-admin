"""第九批交付单元回归测试（BL-039 / BL-040 / BL-041 / BL-048 / BL-049）。"""

from __future__ import annotations

import inspect
import logging
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.ai.analysis import (
    CODE_FIX_SUPPORTED_PROMPT_VERSIONS,
    DRAFT_FORMULA,
    DRAFT_PYTHON,
    DRAFT_SQL,
    PROPOSAL_INTENTS,
    AnalysisTurn,
    AssistantInput,
    Catalog,
    draft_kind,
    explain_kind,
    parse_question,
)
from app.core.errors import AppError, ErrorCode
from app.db import alembic_env
from app.db.tenant.analysis import AnalysisAutonomousStep
from app.modules.analysis import export_service, model_access
from app.modules.analysis.autonomous_service import (
    _AutonomousCodebook,
    _parse_optional_uuid,
    _proven_protected_summary_source_ids,
    _render_codes_for_display,
)
from app.modules.analysis.proposal_service import (
    _extract_code_fix_semantics,
    _map_issue_to_diagnostic_code,
)
from app.modules.analysis.schemas import DraftContent, DraftPlan, ProposalBase
from scripts import analysis_migration_preflight


def test_bl041_facts_regex_rejects_free_chinese_person_and_dept_phrases() -> None:
    """BL-041：自由中文人物/部门查询不得误命中通用 facts，分组查询必须走 Comparison 严格校验。"""
    for rejected in (
        "李四入职时间是多少",
        "研发部平均工资是多少",
        "张三工资是多少",
        "王芳绩效是多少",
        "销售部员工数有多少",
    ):
        with pytest.raises(AppError) as exc_info:
            parse_question(rejected)
        assert exc_info.value.code is ErrorCode.VALIDATION_FAILED

    # 带「的」或部门人数查询由 Comparison 本地分组查找承接（非无条件通用 facts）
    for group_q, expected_group in (("张三的工资是多少", "张三"), ("财务部人数有多少", "财务部")):
        intent, cmp = parse_question(group_q)
        assert intent == "facts"
        assert cmp is not None
        assert cmp.group == expected_group

    for accepted in (
        "本次汇总结果是多少",
        "人数有多少",
        "字段销售额是多少",
        "指标均价是多少",
        "price是多少",
        "[销售额]是多少",
        "销售额的平均值是多少",
        "哪个部门的销售额最高",
    ):
        intent, _cmp = parse_question(accepted)
        assert intent == "facts", f"期望识别为 facts：{accepted} -> {intent}"


def test_bl040_code_explain_fix_intents_closed_enum_and_semantic_guards() -> None:
    """BL-040：代码解释只读、代码修复受封闭枚举与本地语义守卫保护、禁止自由字串与盲目覆写自定义逻辑。"""
    # 1. 只读代码解释意图（不在 PROPOSAL_INTENTS，不绑定 draft_kind）
    for text, expected_intent, expected_kind in (
        ("解释当前 SQL 代码", "sql_explain", "sql"),
        ("说明这段 Python 脚本", "python_explain", "python"),
        ("解读当前公式表达式", "formula_explain", "formula"),
    ):
        intent, _ = parse_question(text)
        assert intent == expected_intent
        assert intent not in PROPOSAL_INTENTS
        assert explain_kind(intent) == expected_kind
        assert draft_kind(intent) is None

    # 2. 受控代码修复意图（在 PROPOSAL_INTENTS，复用 DRAFT_* 工具与原门禁）
    for text, expected_intent, expected_kind, expected_tool in (
        ("修复当前报错 SQL 代码", "sql_fix", "sql", DRAFT_SQL),
        ("修复当前报错 Python 代码", "python_fix", "python", DRAFT_PYTHON),
        ("修复当前报错公式", "formula_fix", "formula", DRAFT_FORMULA),
    ):
        intent, _ = parse_question(text)
        assert intent == expected_intent
        assert intent in PROPOSAL_INTENTS
        assert draft_kind(intent) == expected_kind
        assert explain_kind(intent) is None
        catalog = Catalog.model_validate(
            {"datasets": (), "types": ("sql", "python", "formula"), "nodes": {}, "edges": ()}
        )

        async def _noop() -> None:
            return None

        turn = AnalysisTurn(intent, catalog, None, _noop, retry_limit=1)
        assert turn.tool == expected_tool

    # 3. 封闭诊断错误枚举：拒绝任意英文业务字符串，仅放行白名单枚举
    with pytest.raises(ValidationError):
        AssistantInput.model_validate(
            {
                "kind": "sql",
                "columns": {"F1": "text"},
                "protected": False,
                "task": "fix",
                "error_code": "secret_customer_acme_corp",
            }
        )
    with pytest.raises(ValidationError):
        ProposalBase.model_validate(
            {
                "turn_id": uuid4(),
                "workspace_id": uuid4(),
                "revision": uuid4(),
                "dataset_id": uuid4(),
                "initial_version": 1,
                "diagnostic_error_code": "arbitrary_client_english_string",
                "draft": DraftContent(dataset_versions={}, definition=DraftPlan(schema_version=2, nodes=[], edges=[])),
            }
        )
    valid_input = AssistantInput.model_validate(
        {
            "kind": "sql",
            "columns": {"F1": "text", "F2": "number"},
            "protected": False,
            "task": "fix",
            "error_code": "sql_syntax_error",
            "operation_hints": ("avg", "group_by"),
            "referenced_columns": ("F1", "F2"),
            "has_existing_code": True,
        }
    )
    assert valid_input.error_code == "sql_syntax_error"
    assert _map_issue_to_diagnostic_code("sql", "unknown_column") == "sql_unknown_column"
    assert _map_issue_to_diagnostic_code("python", "forbidden_import") == "python_forbidden_import"
    assert _map_issue_to_diagnostic_code("formula", "anything_else") == "validation_failed"

    # 4. 本地结构化语义提取：可表达逻辑保留算子+F代号，复杂自定义逻辑 Fail-Closed 标记不可表达
    ops, refs, unrecognized = _extract_code_fix_semantics(
        kind="sql",
        code_text="SELECT brand, AVG(price) FROM bad_table GROUP BY brand",
        col_name_to_code={"brand": "F1", "price": "F2"},
    )
    assert unrecognized is False
    assert set(ops) == {"avg", "group_by"}
    assert refs == ("F1", "F2")

    _, _, cte_unrecognized = _extract_code_fix_semantics(
        kind="sql",
        code_text="WITH t AS (SELECT brand FROM dataset) SELECT * FROM t JOIN other ON t.brand = other.brand",
        col_name_to_code={"brand": "F1"},
    )
    assert cte_unrecognized is True

    _, _, py_loop_unrecognized = _extract_code_fix_semantics(
        kind="python",
        code_text="def compute(df):\n    out = []\n    for x in range(10):\n        out.append(x)\n    return df",
        col_name_to_code={"price": "F1"},
    )
    assert py_loop_unrecognized is True

    _, _, formula_custom_unrecognized = _extract_code_fix_semantics(
        kind="formula",
        code_text="custom_udf(price, 10)",
        col_name_to_code={"price": "F1"},
    )
    assert formula_custom_unrecognized is True

    # 5. 提示词版本锁守卫：sql_fix 在 v7 拒绝，v8 放行
    assert "v8" in CODE_FIX_SUPPORTED_PROMPT_VERSIONS
    assert "v7" not in CODE_FIX_SUPPORTED_PROMPT_VERSIONS
    catalog = Catalog.model_validate({"datasets": (), "types": ("sql",), "nodes": {}, "edges": ()})

    async def _noop_check() -> None:
        return None

    fix_turn = AnalysisTurn("sql_fix", catalog, None, _noop_check, retry_limit=1, node_input=valid_input)
    with pytest.raises(AppError) as ver_exc:
        fix_turn.assemble("v7")
    assert (ver_exc.value.detail or {}).get("reason") == "ai_prompt_version_incompatible"
    msgs, _params, _chars = fix_turn.assemble("v8")
    assert len(msgs) == 1
    assert "sql_syntax_error" in repr(msgs)
    assert "avg" in repr(msgs)


def test_bl039_model_tier_grants_corrupted_fails_fast_and_logs_warning(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """BL-039：损坏的 analysis.model_tier_grants 配置必须 Fail-Fast 拦截并记录脱敏警告。"""
    tid = uuid4()
    for bad_raw in ("{not-json", '["bad"]', '{"not-a-uuid":"summary"}', '{"*":"detail"}', f'{{"{uuid4()}":"super"}}'):
        monkeypatch.setattr(model_access, "get_tenant_override_config_value", lambda _k, _tid, v=bad_raw: v)
        with caplog.at_level(logging.WARNING):
            with pytest.raises(AppError) as exc_info:
                model_access.read_tenant_model_tier_grants(tid)
            assert exc_info.value.code is ErrorCode.AI_UNAVAILABLE
            assert (exc_info.value.detail or {}).get("reason") == "model_tier_grants_corrupted"
        grants, corrupted = model_access.inspect_tenant_model_tier_grants(tid)
        assert grants == {}
        assert corrupted is True
    assert any("租户逐模型数据访问授权配置" in rec.message for rec in caplog.records)


def test_bl041_autonomous_uuid_fail_fast_node_alias_and_scoped_protected_summary() -> None:
    """BL-041：_parse_optional_uuid Fail-Fast、N 代号可读别名、受保护汇总按血缘精确到已汇总数据集。"""
    uid = uuid4()
    assert _parse_optional_uuid(None) is None
    assert _parse_optional_uuid("   ") is None
    assert _parse_optional_uuid(uid) == uid
    assert _parse_optional_uuid(str(uid)) == uid
    with pytest.raises(AppError) as bad_uuid_exc:
        _parse_optional_uuid("not-a-uuid")
    assert bad_uuid_exc.value.code is ErrorCode.VALIDATION_FAILED
    with pytest.raises(AppError):
        _parse_optional_uuid(12345)

    cb = _AutonomousCodebook(
        dataset_code_by_source_node_id={"src1": "D1"},
        dataset_name_by_code={"D1": "市场表"},
        node_id_to_code={"agg_01": "N1"},
        node_code_to_id={"agg_01": "agg_01"} if False else {"N1": "agg_01"},
        node_code_to_display={"N1": "按品牌均价汇总"},
        col_name_to_code={"price": "F1"},
        col_code_to_name={"F1": "price"},
        value_code_to_literal={},
    )
    rendered = _render_codes_for_display("节点 N1 按 F1 完成分析", cb)
    assert "按品牌均价汇总" in rendered
    assert "agg_01" not in rendered

    ds_a = str(uuid4())
    ds_b = str(uuid4())
    working_plan: dict[str, Any] = {
        "nodes": [
            {"id": "src_a", "type": "dataset", "config": {"dataset_id": ds_a}},
            {"id": "agg_a", "type": "aggregate", "config": {}},
            {"id": "src_b", "type": "dataset", "config": {"dataset_id": ds_b}},
            {"id": "out_b", "type": "output", "config": {}},
        ],
        "edges": [
            {"id": "e1", "source": "src_a", "target": "agg_a"},
            {"id": "e2", "source": "src_b", "target": "out_b"},
        ],
    }
    step_agg_a = AnalysisAutonomousStep(
        evidence_json={
            "nodes_executed": True,
            "execution_summary": {"node_id": "agg_a", "node_type": "aggregate", "schema_only": False},
        }
    )
    step_bare_out_b = AnalysisAutonomousStep(
        evidence_json={
            "nodes_executed": True,
            "execution_summary": {"node_id": "out_b", "node_type": "output", "schema_only": False},
        }
    )
    proven = _proven_protected_summary_source_ids([step_agg_a, step_bare_out_b], working_plan)
    # 仅经 aggregate 真实执行的 ds_a 获认定；未汇总的裸 output 分支 ds_b 严禁获得受保护汇总豁免！
    assert proven == frozenset({f"dataset:{ds_a}"})
    assert f"dataset:{ds_b}" not in proven


def test_bl049_corrupted_export_snapshot_returns_none_not_500() -> None:
    """BL-049：损坏导出快照触发 KeyError/TypeError 时必须 fail-closed 返回 None 而非 500。"""
    corrupted = {
        "node_id": "out_1",
        "plan_snapshot": {
            "schema_version": 2,
            "nodes": [{"id": "out_1", "type": "output", "config": None}],
            "edges": [],
        },
    }
    assert export_service._resolve_snapshot_extra_operations_by_source(corrupted) is None


def test_bl048_engineering_hygiene_market_baseline_preflight_env_and_alembic_defaults(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """BL-048：market_baseline 已移出 app/、preflight 支持环境变量、alembic_env._run 默认参数一致。"""
    backend_root = Path(__file__).resolve().parents[2]
    assert not (backend_root / "app/modules/analysis/market_baseline.py").exists()
    assert (backend_root / "tests/fixtures/market_baseline.py").is_file()

    # preflight 缺失环境变量与参数时清晰报错返回 2
    monkeypatch.delenv("TENANT_DATABASE_URL", raising=False)
    rc = analysis_migration_preflight.main(["inventory"])
    assert rc == 2
    assert "TENANT_DATABASE_URL" in capsys.readouterr().err

    # preflight 优先从 TENANT_DATABASE_URL 环境变量读取（不经 argv 暴露口令）
    captured: list[str] = []

    async def _fake_inv(url: str) -> dict[str, object]:
        captured.append(url)
        return {"ok": True}

    monkeypatch.setenv("TENANT_DATABASE_URL", "postgresql+psycopg://u:secret_pw@127.0.0.1:55444/t_demo")
    monkeypatch.setattr(analysis_migration_preflight, "_run_inventory", _fake_inv)
    rc_ok = analysis_migration_preflight.main(["inventory"])
    assert rc_ok == 0
    assert captured == ["postgresql+psycopg://u:secret_pw@127.0.0.1:55444/t_demo"]
    stdout_text = capsys.readouterr().out
    assert "secret_pw" not in stdout_text

    # alembic_env._run 参数默认风格与 run_migrations 一致
    sig = inspect.signature(alembic_env._run)
    assert sig.parameters["include_object"].default is None
    assert sig.parameters["include_name"].default is None
    assert sig.parameters["preflight"].default is None
