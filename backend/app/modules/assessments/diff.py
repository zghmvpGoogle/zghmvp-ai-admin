"""考核公式规范化哈希、月度版本自动对比与确定性本地提取模型（v2 Pack 5）。

不注册为 AI 工具：纯函数哈希/对比与本地离线测试提取辅助仅由考核服务层调用。
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from typing import Any, Final, cast
from uuid import UUID

from pydantic import JsonValue
from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, ToolCallPart, UserPromptPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from app.engine.formulas.models import (
    AchievementRateStep,
    CapFloorStep,
    FormulaDefinition,
    InputBindingSpec,
    InputColumnType,
    MetricDefinition,
    PiecewiseBand,
    PiecewiseScoreStep,
    RatioStep,
    RoundingMode,
    TotalScoreRule,
    ValidationRuleSpec,
)
from app.modules.assessments.schemas import (
    FormulaDiffResponse,
    FormulaMetricDiffItem,
    FormulaMetricFieldChange,
)

_METRIC_DIFF_FIELDS: Final[tuple[str, ...]] = (
    "name",
    "weight",
    "input_columns",
    "steps",
    "precision_scale",
    "source_excerpt",
)


def compute_definition_hash(formula: FormulaDefinition) -> str:
    """计算考核公式定义的规范化 JSON SHA-256 摘要（64 位小写十六进制）。"""
    canonical = json.dumps(
        formula.model_dump(mode="json"),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def compute_metric_hash(metric: MetricDefinition) -> str:
    """计算单个考核指标定义的规范化 JSON SHA-256 摘要（64 位小写十六进制）。"""
    canonical = json.dumps(
        metric.model_dump(mode="json"),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def validate_extracted_formula(
    formula: FormulaDefinition,
    *,
    scheme_code: str,
    scheme_name: str,
    effective_month: str,
    version_no: int,
) -> FormulaDefinition:
    """校验 AI 提取产出的 FormulaDefinition：每条指标必须含非空原文出处 source_excerpt（1–500 字）。"""
    normalized_metrics: list[MetricDefinition] = []
    for metric in formula.metrics:
        raw_excerpt = metric.source_excerpt
        if raw_excerpt is None or not raw_excerpt.strip():
            raise ValueError(f"指标 {metric.code}（{metric.name}）缺少必填的考核方案原文出处 source_excerpt")
        clean_excerpt = raw_excerpt.strip()
        if len(clean_excerpt) > 500:
            raise ValueError(f"指标 {metric.code} 的原文出处长度超过 500 字上限")
        normalized_metrics.append(metric.model_copy(update={"source_excerpt": clean_excerpt}))

    # 对齐系统权威方案编码、生效月份与版本号（名称保留模型提取或回退方案名）
    normalized_name = formula.name.strip() if formula.name.strip() else scheme_name
    updated = formula.model_copy(
        update={
            "formula_code": scheme_code.replace("-", "_"),
            "version": version_no,
            "name": normalized_name[:100],
            "effective_month": effective_month,
            "metrics": normalized_metrics,
        }
    )
    return FormulaDefinition.model_validate(updated.model_dump(mode="python"))


def diff_formula_definitions(
    *,
    formula_version_id: UUID,
    effective_month: str,
    current: FormulaDefinition,
    baseline: FormulaDefinition | None,
    baseline_version_id: UUID | None = None,
    baseline_effective_month: str | None = None,
    baseline_version_no: int | None = None,
) -> FormulaDiffResponse:
    """按 metric.code 对比当前公式与基线已发布公式，逐指标归类 added / removed / modified / unchanged。"""
    current_by_code = {m.code: m for m in current.metrics}
    baseline_by_code = {m.code: m for m in baseline.metrics} if baseline is not None else {}

    ordered_codes: list[str] = [m.code for m in current.metrics]
    if baseline is not None:
        ordered_codes.extend(m.code for m in baseline.metrics if m.code not in current_by_code)

    items: list[FormulaMetricDiffItem] = []
    added_count = 0
    removed_count = 0
    modified_count = 0
    unchanged_count = 0

    for code in ordered_codes:
        cur = current_by_code.get(code)
        base = baseline_by_code.get(code)
        if cur is not None and base is None:
            added_count += 1
            items.append(
                FormulaMetricDiffItem(
                    metric_code=code,
                    metric_name=cur.name,
                    change_type="added",
                    changed_fields=[],
                )
            )
        elif cur is None and base is not None:
            removed_count += 1
            items.append(
                FormulaMetricDiffItem(
                    metric_code=code,
                    metric_name=base.name,
                    change_type="removed",
                    changed_fields=[],
                )
            )
        elif cur is not None and base is not None:
            cur_dump = cur.model_dump(mode="json")
            base_dump = base.model_dump(mode="json")
            changes = [
                FormulaMetricFieldChange(
                    field=field_name,
                    before=cast(JsonValue, base_dump.get(field_name)),
                    after=cast(JsonValue, cur_dump.get(field_name)),
                )
                for field_name in _METRIC_DIFF_FIELDS
                if cur_dump.get(field_name) != base_dump.get(field_name)
            ]
            if changes:
                modified_count += 1
                items.append(
                    FormulaMetricDiffItem(
                        metric_code=code,
                        metric_name=cur.name,
                        change_type="modified",
                        changed_fields=changes,
                    )
                )
            else:
                unchanged_count += 1
                items.append(
                    FormulaMetricDiffItem(
                        metric_code=code,
                        metric_name=cur.name,
                        change_type="unchanged",
                        changed_fields=[],
                    )
                )

    return FormulaDiffResponse(
        formula_version_id=formula_version_id,
        effective_month=effective_month,
        baseline_version_id=baseline_version_id,
        baseline_effective_month=baseline_effective_month,
        baseline_version_no=baseline_version_no,
        added_count=added_count,
        removed_count=removed_count,
        modified_count=modified_count,
        unchanged_count=unchanged_count,
        items=items,
    )


def _extract_weight_ratio(line: str, default: float) -> float:
    m = re.search(r"权重\s*[:：]?\s*(\d+(?:\.\d+)?)\s*%", line)
    if m:
        val = float(m.group(1)) / 100.0
        if 0.0 < val <= 1.0:
            return round(val, 4)
    return default


def _build_formula_from_filtered_prompt(payload: dict[str, Any]) -> FormulaDefinition:
    """基于已脱敏的外发载荷确定性构造结构化 FormulaDefinition（每条指标附带原文摘录）。"""
    raw_code = str(payload.get("scheme_code") or "monthly_assessment").replace("-", "_")
    scheme_name = str(payload.get("scheme_name") or "月度考核方案")[:100]
    effective_month = str(payload.get("effective_month") or "2026-12")
    version_no = int(payload.get("version_no") or 1)
    doc_text = str(payload.get("document_text") or "")

    lines = [ln.strip() for ln in doc_text.splitlines() if ln.strip()]
    sales_line = next((ln for ln in lines if any(k in ln for k in ("销售", "业绩", "营收", "达成率"))), None)
    collection_line = next((ln for ln in lines if any(k in ln for k in ("回款", "收款", "开票", "占比"))), None)
    quality_line = next((ln for ln in lines if any(k in ln for k in ("质量", "缺陷", "差错", "客诉"))), None)

    inputs: list[InputBindingSpec] = [
        InputBindingSpec(column_name="employee_no", label="员工工号", data_type=InputColumnType.STRING),
        InputBindingSpec(column_name="department_code", label="部门编码", data_type=InputColumnType.STRING),
    ]
    metrics: list[MetricDefinition] = []

    if sales_line is not None or (collection_line is None and quality_line is None):
        excerpt = (sales_line or (lines[0] if lines else f"{scheme_name} 核心业绩达成率考核条款"))[:500]
        inputs.extend(
            [
                InputBindingSpec(
                    column_name="sales_actual", label="实际销售额", data_type=InputColumnType.FLOAT, min_value=0.0
                ),
                InputBindingSpec(
                    column_name="sales_target", label="目标销售额", data_type=InputColumnType.FLOAT, min_value=0.0
                ),
            ]
        )
        metrics.append(
            MetricDefinition(
                code="sales_achievement",
                name="销售业绩达成率",
                weight=_extract_weight_ratio(excerpt, 0.6 if collection_line is not None else 1.0),
                input_columns=["sales_actual", "sales_target"],
                steps=[
                    AchievementRateStep(actual_column="sales_actual", target_column="sales_target"),
                    PiecewiseScoreStep(
                        mode="linear",
                        bands=[
                            PiecewiseBand(min_value=0.0, max_value=0.8, score=0.0, end_score=60.0),
                            PiecewiseBand(min_value=0.8, max_value=1.0, score=60.0, end_score=100.0),
                            PiecewiseBand(min_value=1.0, max_value=1.2, include_max=True, score=100.0, end_score=120.0),
                            PiecewiseBand(min_value=1.2, max_value=None, include_min=False, score=120.0),
                        ],
                        default_score=0.0,
                    ),
                    CapFloorStep(min_score=0.0, max_score=120.0),
                ],
                source_excerpt=excerpt,
            )
        )

    if collection_line is not None:
        excerpt = collection_line[:500]
        inputs.extend(
            [
                InputBindingSpec(
                    column_name="collection_amount", label="回款金额", data_type=InputColumnType.FLOAT, min_value=0.0
                ),
                InputBindingSpec(
                    column_name="invoice_amount", label="开票金额", data_type=InputColumnType.FLOAT, min_value=0.0
                ),
            ]
        )
        metrics.append(
            MetricDefinition(
                code="collection_ratio",
                name="回款占比得分",
                weight=_extract_weight_ratio(excerpt, 0.4),
                input_columns=["collection_amount", "invoice_amount"],
                steps=[
                    RatioStep(numerator_column="collection_amount", denominator_column="invoice_amount"),
                    PiecewiseScoreStep(
                        mode="step",
                        bands=[
                            PiecewiseBand(min_value=0.95, max_value=None, score=100.0),
                            PiecewiseBand(min_value=0.85, max_value=0.95, score=85.0),
                            PiecewiseBand(min_value=0.70, max_value=0.85, score=70.0),
                            PiecewiseBand(min_value=None, max_value=0.70, score=50.0),
                        ],
                        default_score=50.0,
                    ),
                ],
                source_excerpt=excerpt,
            )
        )

    if quality_line is not None:
        excerpt = quality_line[:500]
        inputs.extend(
            [
                InputBindingSpec(
                    column_name="defect_count", label="实际缺陷数", data_type=InputColumnType.FLOAT, min_value=0.0
                ),
                InputBindingSpec(
                    column_name="defect_target", label="缺陷控制上限", data_type=InputColumnType.FLOAT, min_value=0.0
                ),
            ]
        )
        metrics.append(
            MetricDefinition(
                code="quality_defect_control",
                name="质量缺陷控制",
                weight=_extract_weight_ratio(excerpt, 0.2),
                input_columns=["defect_count", "defect_target"],
                steps=[
                    AchievementRateStep(
                        actual_column="defect_count",
                        target_column="defect_target",
                        direction="lower_is_better",
                        zero_actual_lower_is_better_fallback=1.5,
                    ),
                    PiecewiseScoreStep(
                        mode="step",
                        bands=[
                            PiecewiseBand(min_value=1.0, max_value=None, score=100.0),
                            PiecewiseBand(min_value=0.8, max_value=1.0, score=80.0),
                            PiecewiseBand(min_value=None, max_value=0.8, score=60.0),
                        ],
                        default_score=60.0,
                    ),
                    CapFloorStep(min_score=40.0, max_score=100.0),
                ],
                source_excerpt=excerpt,
            )
        )

    return FormulaDefinition(
        formula_code=raw_code,
        version=version_no,
        name=scheme_name,
        effective_month=effective_month,
        precision_scale=2,
        rounding_mode=RoundingMode.HALF_UP,
        inputs=inputs,
        validation=ValidationRuleSpec(key_column="employee_no", department_column="department_code"),
        metrics=metrics,
        total_score=TotalScoreRule(normalize_weights=False, rank_method="min", tie_breaker_columns=["employee_no"]),
    )


def build_deterministic_extraction_model() -> FunctionModel:
    """构造离线开发/测试用确定性 Pydantic AI FunctionModel（零外部网络请求，严格按原文摘录提取）。"""

    def _respond(messages: Sequence[ModelMessage], info: AgentInfo) -> ModelResponse:
        user_payload: dict[str, Any] = {}
        for msg in reversed(messages):
            if isinstance(msg, ModelRequest):
                for part in msg.parts:
                    if isinstance(part, UserPromptPart) and isinstance(part.content, str):
                        try:
                            parsed = json.loads(part.content)
                            if isinstance(parsed, dict):
                                user_payload = parsed
                                break
                        except json.JSONDecodeError:
                            user_payload = {"document_text": part.content}
                            break
            if user_payload:
                break

        formula = _build_formula_from_filtered_prompt(user_payload)
        tool_name = info.output_tools[0].name if info.output_tools else "final_result"
        return ModelResponse(
            parts=[
                ToolCallPart(
                    tool_name=tool_name,
                    args=formula.model_dump(mode="json"),
                    tool_call_id="deterministic_assessment_extract_1",
                )
            ]
        )

    return FunctionModel(_respond)


__all__ = [
    "build_deterministic_extraction_model",
    "compute_definition_hash",
    "compute_metric_hash",
    "diff_formula_definitions",
    "validate_extracted_formula",
]
