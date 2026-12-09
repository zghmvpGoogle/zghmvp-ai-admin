"""考核域 AI 外发白名单脱敏与纯函数指标规则解释单元测试（#218）。"""

from __future__ import annotations

import json

from pydantic_ai.messages import ModelRequest, ToolReturnPart

from app.ai.egress import EGRESS_WHITELIST, filter_for_egress, project_for_egress
from app.db.ai_enums import AiScene
from app.engine.formulas.models import (
    AchievementRateStep,
    AdjustmentStep,
    CapFloorStep,
    CustomOperatorStep,
    PiecewiseBand,
    PiecewiseScoreStep,
    RatioStep,
)
from app.modules.assessments.results_service import explain_metric_definition_steps


def test_assessment_record_summary_egress_strips_all_employee_identifiers() -> None:
    """单条考核结果摘要外发白名单严格剥离工号、姓名、账号与手机号，仅保留匿名序号与指标计算信息。"""
    raw = {
        "page_key": "assessments.result",
        "record_count": 1,
        "record": {
            "employee_label": "员工 #1",
            "employee_id": "00000000-0000-4000-8000-000000000999",
            "employee_no": "EMP-SECRET-001",
            "employee_name": "张三绝密姓名",
            "display_name": "张三绝密姓名",
            "phone": "13800138001",
            "employee_phone": "138****8001",
            "employee_phone_level": "mask",
            "scheme_code": "sales_monthly",
            "scheme_name": "销售月度考核",
            "assessment_month": "2026-11",
            "department_name": "销售一部",
            "total_score": 88.5,
            "rank": 2,
            "department_rank": 1,
            "metrics": [
                {
                    "metric_code": "sales_achievement",
                    "metric_name": "销售额达成",
                    "achievement_rate": 1.05,
                    "unclamped_score": 102.0,
                    "final_metric_score": 100.0,
                    "weight": 0.6,
                    "weighted_score": 60.0,
                    "employee_no": "EMP-NESTED",
                    "calculation_steps": [
                        {
                            "step_no": 1,
                            "op_label": "达成率计算",
                            "description": "正向指标达成率：105%",
                            "output_value": 1.05,
                        }
                    ],
                }
            ],
        },
    }

    projected = project_for_egress(AiScene.RECORD_SUMMARY, raw)
    dumped = json.dumps(projected, ensure_ascii=False)

    assert "员工 #1" in dumped
    assert "销售一部" in dumped
    assert "88.5" in dumped
    assert "销售额达成" in dumped
    forbidden_tokens = (
        "EMP-SECRET-001",
        "EMP-NESTED",
        "张三绝密姓名",
        "13800138001",
        "138****8001",
        "00000000-0000-4000-8000-000000000999",
    )
    for forbidden_token in forbidden_tokens:
        assert forbidden_token not in dumped


def test_assessment_list_filter_egress_keeps_scoped_options_and_drops_pii() -> None:
    """考核结果自然语言筛选外发白名单仅允许可见方案/月份/部门与分数区间，剥离任何员工标识。"""
    raw = {
        "page_key": "assessments.results",
        "query": "销售一部 80 分以下的人，联系 13900139000",
        "available_schemes": [{"scheme_id": "s-1", "scheme_code": "sales", "name": "月度销售"}],
        "available_months": ["2026-11"],
        "visible_departments": [{"department_id": "d-1", "name": "销售一部"}],
        "current_filter": {
            "min_score": 60,
            "max_score": 90,
            "sort_by": "total_score",
            "sort_order": "desc",
            "keyword": "张三 E1001",
        },
        "employee_no": "EMP001",
        "employee_name": "王小明",
        "phone": "13900139000",
    }

    projected = project_for_egress(AiScene.LIST_FILTER, raw)
    dumped = json.dumps(projected, ensure_ascii=False)

    assert "available_schemes" in projected
    assert "available_months" in projected
    assert "visible_departments" in projected
    assert "13900139000" not in dumped
    assert "[手机号]" in projected["query"]
    assert "EMP001" not in dumped
    assert "王小明" not in dumped
    assert "张三" not in dumped
    assert "E1001" not in dumped
    assert "keyword" not in projected.get("current_filter", {})
    assert "min_score" in EGRESS_WHITELIST[AiScene.LIST_FILTER]
    assert "max_score" in EGRESS_WHITELIST[AiScene.LIST_FILTER]


def test_assessment_tool_return_egress_structurally_strips_employee_pii() -> None:
    """即使考核只读工具返回意外混入 employee_no/employee_name/phone，filter_for_egress 仍会结构化剥离。"""
    poisoned_summary = {
        "scheme_code": "sales_nov",
        "scheme_name": "销售考核",
        "assessment_month": "2026-11",
        "participant_count": 2,
        "average_score": 85.0,
        "top_samples": [
            {
                "employee_label": "员工 #1",
                "department_name": "销售一部",
                "total_score": 92.0,
                "rank": 1,
                "department_rank": 1,
                "employee_id": "emp-uuid-secret",
                "employee_no": "EMP-LEAK-001",
                "employee_name": "李泄露",
                "display_name": "李泄露展示名",
                "phone": "13700137001",
                "employee_phone": "137****7001",
            }
        ],
    }

    filtered = filter_for_egress(
        AiScene.ASSISTANT_CHAT,
        [
            ModelRequest(
                parts=[
                    ToolReturnPart(
                        tool_name="assessment_results_summary",
                        tool_call_id="tc_assess_1",
                        content=poisoned_summary,
                    )
                ]
            )
        ],
    )
    req = filtered[0]
    assert isinstance(req, ModelRequest)
    part = req.parts[0]
    assert isinstance(part, ToolReturnPart)
    dumped = json.dumps(part.content, ensure_ascii=False)

    assert "员工 #1" in dumped
    assert "销售一部" in dumped
    assert "92.0" in dumped
    for leaked in ("emp-uuid-secret", "EMP-LEAK-001", "李泄露", "13700137001", "137****7001"):
        assert leaked not in dumped


def test_explain_metric_definition_steps_covers_all_operators() -> None:
    """指标规则中文解释器完整覆盖 6 类算子，不依赖任何员工个人数据。"""
    labels = {
        "sales_actual": "实际销售额",
        "sales_target": "目标销售额",
        "collected": "回款金额",
        "billed": "开票金额",
        "defect_actual": "缺陷件数",
        "defect_target": "缺陷上限",
        "bonus": "加分项",
    }
    steps = [
        RatioStep(op="ratio", numerator_column="collected", denominator_column="billed", zero_denominator_fallback=0.0),
        AchievementRateStep(
            op="achievement_rate",
            actual_column="sales_actual",
            target_column="sales_target",
            direction="higher_is_better",
            zero_target_fallback=0.0,
        ),
        AchievementRateStep(
            op="achievement_rate",
            actual_column="defect_actual",
            target_column="defect_target",
            direction="lower_is_better",
            zero_target_fallback=0.0,
            zero_actual_lower_is_better_fallback=1.2,
        ),
        PiecewiseScoreStep(
            op="piecewise_score",
            mode="linear",
            bands=[
                PiecewiseBand(min_value=0.8, max_value=1.0, include_min=True, include_max=True, score=60, end_score=100)
            ],
            default_score=0,
        ),
        AdjustmentStep(op="adjustment", column="bonus", operation="add", null_fill=0),
        CapFloorStep(op="cap_floor", min_score=0, max_score=120),
        CustomOperatorStep(op="custom", operator_name="custom_bonus", params={"factor": 1.5}),
    ]

    explained = explain_metric_definition_steps(steps=steps, input_labels=labels, precision_scale=2)
    assert len(explained) == 7
    assert explained[0].op_label == "占比计算"
    assert "回款金额" in explained[0].description
    assert explained[1].op_label == "达成率计算"
    assert "正向达成率" in explained[1].description
    assert explained[2].op_label == "达成率计算"
    assert "逆向达成率" in explained[2].description
    assert explained[3].op_label == "分段线性插值"
    assert "60–100" in explained[3].description
    assert explained[4].op_label == "加减分调整"
    assert "叠加" in explained[4].description
    assert explained[5].op_label == "封顶保底裁剪"
    assert "封顶 120" in explained[5].description
    assert explained[6].op_label == "自定义算子"
    assert "custom_bonus" in explained[6].description
