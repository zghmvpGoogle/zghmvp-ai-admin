"""考核域 AI 只读工具与页面 AI 规格（#218）。

安全不变量：
- 仅注册只读工具（assessment_results_summary / assessment_indicator_explain）与只读页面 AI 规格
  （assessments.results 列表筛选 / assessments.result 单条受限摘要），严禁注册任何考核写入或触发计算工具；
- 全部查询经 assessments.results_service 统一数据范围引擎（按计算时固化主部门）执行；
- 外发给模型的所有考核数据严格遵循白名单：绝不发送员工工号、姓名、账号或手机号，员工仅以匿名序号（员工 #1…）代替。
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from typing import Any, Final
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from app.ai.agent import AiRunDeps
from app.ai.tools.registry import (
    ListFilterContextBundle,
    RecordSummaryContextBundle,
    ToolRisk,
    ai_list_filter,
    ai_record_summary,
    ai_tool,
)
from app.auth.permissions import ASSESSMENT_RESULT_READ
from app.core.errors import AppError, ErrorCode
from app.db.ai_enums import AiScene
from app.modules.assessments import results_service
from app.modules.assessments.schemas import (
    AssessmentResultSortBy,
    AssessmentResultSortOrder,
    ListAssessmentResultsQuery,
)
from app.tenancy import open_tenant_session

_YEAR_MONTH_RE: Final[re.Pattern[str]] = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
_IDENTITY_INPUT_COLUMNS: Final[frozenset[str]] = frozenset(
    {
        "employee_no",
        "employee_name",
        "display_name",
        "employee_id",
        "account_id",
        "phone",
        "mobile",
        "employee_phone",
        "email",
        "id_card",
        "username",
        "login",
    }
)


# ---------------------------------------------------------------------------
# 助手只读工具 1：assessment_results_summary（考核结果摘要，匿名化口径）
# ---------------------------------------------------------------------------


class AssessmentResultsSummaryParams(BaseModel):
    """assessment_results_summary 只读工具入参。"""

    model_config = ConfigDict(extra="forbid")

    scheme: str | None = Field(
        default=None,
        max_length=120,
        description="考核方案名称、编码或编号（选填；留空时默认取当前可见范围内最近计算的考核方案）",
    )
    assessment_month: str | None = Field(
        default=None,
        pattern=r"^\d{4}-(0[1-9]|1[0-2])$",
        description="考核月份（YYYY-MM 格式，选填；留空时默认取该方案当前可见的最新考核月份）",
    )
    department: str | None = Field(
        default=None,
        max_length=120,
        description="固化部门名称或编号（选填；仅在当前用户数据范围内筛选，范围外部门不返回任何数据）",
    )
    sample_limit: int = Field(
        default=5,
        ge=0,
        le=10,
        description="返回的高分与低分匿名样例条数上限（0–10，默认 5；员工以「员工 #1」等匿名序号表示）",
    )


class AiAssessmentScoreBand(BaseModel):
    """分数段人数分布项。"""

    model_config = ConfigDict(extra="forbid")

    band_label: str = Field(description="分数段名称")
    count: int = Field(ge=0, description="该分数段人数")
    ratio: float = Field(ge=0.0, le=1.0, description="占当前可见参评人数的比例")


class AiAssessmentDepartmentAverage(BaseModel):
    """固化部门考核得分汇总项。"""

    model_config = ConfigDict(extra="forbid")

    department_name: str = Field(description="计算时固化部门名称")
    participant_count: int = Field(ge=0, description="部门可见参评人数")
    average_score: float = Field(description="部门平均分")
    min_score: float = Field(description="部门最低分")
    max_score: float = Field(description="部门最高分")


class AiAssessmentMetricAverage(BaseModel):
    """分项指标平均分汇总项。"""

    model_config = ConfigDict(extra="forbid")

    metric_code: str = Field(description="指标编码")
    metric_name: str = Field(description="指标中文名称")
    average_score: float = Field(description="可见范围内该指标平均得分")
    weight: float = Field(description="指标权重")


class AiAssessmentAnonymousSample(BaseModel):
    """匿名化考核结果样例（严禁包含工号、姓名或手机号）。"""

    model_config = ConfigDict(extra="forbid")

    employee_label: str = Field(description="匿名员工序号，如「员工 #1」")
    department_name: str = Field(description="计算时固化部门名称")
    total_score: float = Field(description="综合总分")
    rank: int = Field(ge=1, description="批次内全员排名")
    department_rank: int = Field(ge=1, description="批次内固化部门排名")


class AssessmentResultsSummaryOutput(BaseModel):
    """assessment_results_summary 工具严格白名单出参模型（零员工 PII）。"""

    model_config = ConfigDict(extra="forbid")

    scheme_code: str = Field(description="考核方案编码")
    scheme_name: str = Field(description="考核方案名称")
    assessment_month: str = Field(description="考核月份（YYYY-MM）")
    department_filter: str | None = Field(default=None, description="当前限定的固化部门名称（未限定部门时为空）")
    formula_version_no: int = Field(ge=1, description="所用已发布公式版本号")
    formula_effective_month: str = Field(description="所用公式生效月份（YYYY-MM）")
    participant_count: int = Field(ge=0, description="当前数据范围内参评人数")
    average_score: float = Field(description="平均分")
    median_score: float = Field(description="中位数")
    min_score: float = Field(description="最低分")
    max_score: float = Field(description="最高分")
    score_bands: list[AiAssessmentScoreBand] = Field(description="10 分一档分数段分布")
    department_averages: list[AiAssessmentDepartmentAverage] = Field(description="各固化部门平均分汇总")
    metric_averages: list[AiAssessmentMetricAverage] = Field(description="逐指标平均分汇总")
    top_samples: list[AiAssessmentAnonymousSample] = Field(description="高分匿名样例列表（以员工序号代替姓名与工号）")
    bottom_samples: list[AiAssessmentAnonymousSample] = Field(
        description="低分匿名样例列表（以员工序号代替姓名与工号）"
    )


@ai_tool(
    name="assessment_results_summary",
    title="考核结果摘要",
    description=(
        "按考核方案、月份与可选固化部门汇总当前用户数据范围内可见的月度考核结果（含参评人数、平均分、中位数、"
        "最高/最低分、分数段分布、各部门均分与匿名序号样例，绝不返回员工工号、姓名或手机号）。"
    ),
    params=AssessmentResultsSummaryParams,
    output=AssessmentResultsSummaryOutput,
    permission=ASSESSMENT_RESULT_READ,
    risk=ToolRisk.READ_ONLY,
    scenes=(AiScene.ASSISTANT_CHAT,),
)
async def assessment_results_summary_tool(
    deps: AiRunDeps,
    params: AssessmentResultsSummaryParams,
) -> AssessmentResultsSummaryOutput:
    now = deps.now()
    async with (
        deps.platform_session_factory() as p_sess,
        open_tenant_session(
            deps.tenant_id,
            platform_session=p_sess,
            engine_pool=deps.engine_pool,
            now=now,
        ) as t_sess,
    ):
        if p_sess.in_transaction():
            await p_sess.rollback()
        async with t_sess.begin():
            await t_sess.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            summary = await results_service.summarize_scoped_assessment_results(
                deps.tenant_context,
                t_sess,
                p_sess,
                scheme=params.scheme,
                assessment_month=params.assessment_month,
                department=params.department,
                sample_limit=params.sample_limit,
            )

    return AssessmentResultsSummaryOutput(
        scheme_code=summary.scheme_code,
        scheme_name=summary.scheme_name,
        assessment_month=summary.assessment_month,
        department_filter=summary.department_filter,
        formula_version_no=summary.formula_version_no,
        formula_effective_month=summary.formula_effective_month,
        participant_count=summary.participant_count,
        average_score=summary.average_score,
        median_score=summary.median_score,
        min_score=summary.min_score,
        max_score=summary.max_score,
        score_bands=[
            AiAssessmentScoreBand(band_label=b.band_label, count=b.count, ratio=b.ratio) for b in summary.score_bands
        ],
        department_averages=[
            AiAssessmentDepartmentAverage(
                department_name=d.department_name,
                participant_count=d.participant_count,
                average_score=d.average_score,
                min_score=d.min_score,
                max_score=d.max_score,
            )
            for d in summary.department_averages
        ],
        metric_averages=[
            AiAssessmentMetricAverage(
                metric_code=m.metric_code,
                metric_name=m.metric_name,
                average_score=m.average_score,
                weight=m.weight,
            )
            for m in summary.metric_averages
        ],
        top_samples=[
            AiAssessmentAnonymousSample(
                employee_label=s.employee_label,
                department_name=s.department_name,
                total_score=s.total_score,
                rank=s.rank,
                department_rank=s.department_rank,
            )
            for s in summary.top_samples
        ],
        bottom_samples=[
            AiAssessmentAnonymousSample(
                employee_label=s.employee_label,
                department_name=s.department_name,
                total_score=s.total_score,
                rank=s.rank,
                department_rank=s.department_rank,
            )
            for s in summary.bottom_samples
        ],
    )


# ---------------------------------------------------------------------------
# 助手只读工具 2：assessment_indicator_explain（指标解释，零员工个人数据）
# ---------------------------------------------------------------------------


class AssessmentIndicatorExplainParams(BaseModel):
    """assessment_indicator_explain 只读工具入参。"""

    model_config = ConfigDict(extra="forbid")

    indicator: str = Field(
        min_length=1,
        max_length=120,
        description="待解释的指标中文名称或指标编码（如「销售额达成」或「sales_achievement」）",
    )
    scheme: str | None = Field(
        default=None,
        max_length=120,
        description="考核方案名称、编码或编号（选填；留空时在当前可见范围内自动匹配）",
    )
    assessment_month: str | None = Field(
        default=None,
        pattern=r"^\d{4}-(0[1-9]|1[0-2])$",
        description="考核月份（YYYY-MM 格式，选填；传入时定位生效月份不晚于该月的已发布公式版本）",
    )


class AiIndicatorInputColumn(BaseModel):
    """指标所需原始输入字段说明。"""

    model_config = ConfigDict(extra="forbid")

    column_name: str = Field(description="输入字段列名")
    label: str = Field(description="字段中文展示名称")
    required: bool = Field(description="是否为必填输入字段")


class AiIndicatorStepExplanation(BaseModel):
    """指标单个算子计算步骤的中文规则说明。"""

    model_config = ConfigDict(extra="forbid")

    step_no: int = Field(ge=1, description="步骤序号（从 1 开始）")
    op: str = Field(description="算子标识")
    op_label: str = Field(description="算子中文名称")
    description: str = Field(description="算子计算规则的简体中文说明")


class AssessmentIndicatorExplainOutput(BaseModel):
    """assessment_indicator_explain 工具严格白名单出参模型（不含任何员工数据）。"""

    model_config = ConfigDict(extra="forbid")

    scheme_code: str = Field(description="所属考核方案编码")
    scheme_name: str = Field(description="所属考核方案名称")
    formula_version_no: int = Field(ge=1, description="已发布公式版本号")
    formula_effective_month: str = Field(description="公式生效月份（YYYY-MM）")
    assessment_month: str | None = Field(default=None, description="查询指定的考核月份（选填）")
    metric_code: str = Field(description="指标编码")
    metric_name: str = Field(description="指标中文名称")
    weight: float = Field(description="指标权重")
    precision_scale: int = Field(ge=0, le=6, description="得分保留小数位数")
    normalize_weights: bool = Field(description="总分汇总是否按权重归一化")
    input_columns: list[AiIndicatorInputColumn] = Field(description="该指标依赖的原始输入列清单")
    source_excerpt: str | None = Field(default=None, description="考核方案原文出处摘录")
    steps: list[AiIndicatorStepExplanation] = Field(description="按计算顺序排列的中文算子规则步骤")
    total_score_rule: str = Field(description="该方案总分汇总与封顶保底规则说明")


@ai_tool(
    name="assessment_indicator_explain",
    title="指标解释",
    description=(
        "解释当前用户可见考核方案中指定指标的权重、小数精度、所需输入字段、方案原文依据与完整中文计算步骤"
        "（仅返回公式规则元数据，绝不含任何员工个人数据）。"
    ),
    params=AssessmentIndicatorExplainParams,
    output=AssessmentIndicatorExplainOutput,
    permission=ASSESSMENT_RESULT_READ,
    risk=ToolRisk.READ_ONLY,
    scenes=(AiScene.ASSISTANT_CHAT,),
)
async def assessment_indicator_explain_tool(
    deps: AiRunDeps,
    params: AssessmentIndicatorExplainParams,
) -> AssessmentIndicatorExplainOutput:
    now = deps.now()
    async with (
        deps.platform_session_factory() as p_sess,
        open_tenant_session(
            deps.tenant_id,
            platform_session=p_sess,
            engine_pool=deps.engine_pool,
            now=now,
        ) as t_sess,
    ):
        if p_sess.in_transaction():
            await p_sess.rollback()
        async with t_sess.begin():
            await t_sess.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            explained = await results_service.explain_scoped_assessment_indicator(
                deps.tenant_context,
                t_sess,
                p_sess,
                indicator=params.indicator,
                scheme=params.scheme,
                assessment_month=params.assessment_month,
            )

    return AssessmentIndicatorExplainOutput(
        scheme_code=explained.scheme_code,
        scheme_name=explained.scheme_name,
        formula_version_no=explained.formula_version_no,
        formula_effective_month=explained.formula_effective_month,
        assessment_month=explained.assessment_month,
        metric_code=explained.metric_code,
        metric_name=explained.metric_name,
        weight=explained.weight,
        precision_scale=explained.precision_scale,
        normalize_weights=explained.normalize_weights,
        input_columns=[
            AiIndicatorInputColumn(column_name=col.column_name, label=col.label, required=col.required)
            for col in explained.input_columns
        ],
        source_excerpt=explained.source_excerpt,
        steps=[
            AiIndicatorStepExplanation(
                step_no=st.step_no,
                op=st.op,
                op_label=st.op_label,
                description=st.description,
            )
            for st in explained.steps
        ],
        total_score_rule=explained.total_score_rule,
    )


# ---------------------------------------------------------------------------
# <AiFilter> 规格：assessments.results（场景 list_filter）
# ---------------------------------------------------------------------------


class AssessmentResultsFilterProposal(BaseModel):
    """模型产出的考核结果列表筛选建议（须经服务端可见方案/月份/固化部门与 ListAssessmentResultsQuery 再校验）。"""

    scheme_id: str | None = Field(
        default=None,
        description="选中的可见考核方案编号、编码或名称（必须来自 available_schemes）",
    )
    scheme_name: str | None = Field(
        default=None,
        description="可选的考核方案中文名称（服务端仅在可见方案范围内映射为 scheme_id）",
    )
    assessment_month: str | None = Field(
        default=None,
        description="考核月份（YYYY-MM 格式，如 2026-11）",
    )
    department_id: str | None = Field(
        default=None,
        description="选中的可见固化部门编号或名称（必须来自 visible_departments）",
    )
    department_name: str | None = Field(
        default=None,
        description="可选的固化部门中文名称（服务端仅在可见部门范围内映射为 department_id）",
    )
    keyword: str | None = Field(
        default=None,
        description="员工关键字（可选，用于匹配姓名或工号）",
    )
    min_score: float | None = Field(default=None, description="综合总分下限（最低分，含边界）")
    max_score: float | None = Field(default=None, description="综合总分上限（最高分，含边界；例如「80 分以下」填 80）")
    sort_by: AssessmentResultSortBy | None = Field(
        default=None,
        description="排序字段：rank（排名）、total_score（总分）、employee_no（工号）、employee_name（姓名）",
    )
    sort_order: AssessmentResultSortOrder | None = Field(
        default=None,
        description="排序方向：asc（升序）或 desc（降序）",
    )
    explanation: str = Field(default="已根据您的意图生成考核结果筛选建议", description="面向用户的中文条件说明")
    unresolved: list[str] = Field(default_factory=list, description="未能匹配或超出当前可见范围的意图片段")


@ai_list_filter(
    "assessments.results",
    permission=ASSESSMENT_RESULT_READ,
    title="考核结果自然语言筛选",
    description="将中文筛选意图转换为考核结果列表结构化筛选条件，仅在调用人可见方案与固化部门范围内映射并校验。",
)
async def prepare_assessment_results_list_filter(
    deps: AiRunDeps,
    query_text: str,
    current_filter: Mapping[str, Any],
) -> ListFilterContextBundle:
    now = deps.now()
    async with (
        deps.platform_session_factory() as p_sess,
        open_tenant_session(
            deps.tenant_id,
            platform_session=p_sess,
            engine_pool=deps.engine_pool,
            now=now,
        ) as t_sess,
    ):
        if p_sess.in_transaction():
            await p_sess.rollback()
        async with t_sess.begin():
            await t_sess.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            options = await results_service.list_assessment_result_options(
                deps.tenant_context,
                t_sess,
                p_sess,
            )

    visible_schemes = [{"scheme_id": str(s.id), "scheme_code": s.code, "name": s.name} for s in options.schemes]
    visible_departments = [
        {"department_id": str(d.department_id), "name": d.department_name} for d in options.departments
    ]
    visible_months = list(options.months)

    scheme_by_id = {str(s.id): s.id for s in options.schemes}
    scheme_by_code = {s.code.lower(): s.id for s in options.schemes}
    scheme_by_name = {s.name.lower(): s.id for s in options.schemes}

    dept_by_id = {str(d.department_id): d.department_id for d in options.departments}
    dept_by_name = {d.department_name.lower(): d.department_id for d in options.departments}

    filter_schema = [
        {
            "field": "scheme_id",
            "label": "考核方案",
            "type": "uuid",
            "description": "必须取自 available_schemes 中的 scheme_id",
        },
        {
            "field": "assessment_month",
            "label": "考核月份",
            "type": "string",
            "description": "YYYY-MM 格式（优先取自 available_months）",
        },
        {
            "field": "department_id",
            "label": "固化部门",
            "type": "uuid",
            "description": "必须取自 visible_departments 中的 department_id",
        },
        {
            "field": "min_score",
            "label": "最低分",
            "type": "number",
            "description": "综合总分下限（例如「90 分以上」填 90）",
        },
        {
            "field": "max_score",
            "label": "最高分",
            "type": "number",
            "description": "综合总分上限（例如「80 分以下」填 80）",
        },
        {
            "field": "sort_by",
            "label": "排序字段",
            "type": "enum",
            "enum_values": ["rank", "total_score", "employee_no", "employee_name"],
            "description": "按排名、总分、工号或姓名排序",
        },
        {
            "field": "sort_order",
            "label": "排序方向",
            "type": "enum",
            "enum_values": ["asc", "desc"],
            "description": "asc 升序，desc 降序",
        },
    ]

    safe_current = {
        k: v
        for k, v in current_filter.items()
        if k
        in {
            "scheme_id",
            "assessment_month",
            "department_id",
            "min_score",
            "max_score",
            "sort_by",
            "sort_order",
            "keyword",
        }
    }
    egress_payload: dict[str, Any] = {
        "page_key": "assessments.results",
        "query": query_text,
        "filter_schema": filter_schema,
        "available_schemes": visible_schemes,
        "available_months": visible_months,
        "visible_departments": visible_departments,
        "current_filter": safe_current,
    }

    def _resolve_visible_scheme(raw_id: str | None, raw_name: str | None) -> tuple[UUID | None, bool]:
        for raw in (raw_id, raw_name):
            if raw is None or not raw.strip():
                continue
            key = raw.strip()
            matched = scheme_by_id.get(key) or scheme_by_code.get(key.lower()) or scheme_by_name.get(key.lower())
            if matched is not None:
                return matched, True
            return None, False
        return None, True

    def _resolve_visible_department(raw_id: str | None, raw_name: str | None) -> tuple[UUID | None, bool]:
        for raw in (raw_id, raw_name):
            if raw is None or not raw.strip():
                continue
            key = raw.strip()
            matched = dept_by_id.get(key) or dept_by_name.get(key.lower())
            if matched is not None:
                return matched, True
            return None, False
        return None, True

    def _validate(raw_output: BaseModel) -> tuple[dict[str, Any], str, list[str]]:
        assert isinstance(raw_output, AssessmentResultsFilterProposal)
        unresolved = [item.strip() for item in raw_output.unresolved if isinstance(item, str) and item.strip()]
        candidate: dict[str, Any] = {}

        resolved_scheme, scheme_ok = _resolve_visible_scheme(raw_output.scheme_id, raw_output.scheme_name)
        if resolved_scheme is not None:
            candidate["scheme_id"] = resolved_scheme
        elif not scheme_ok:
            unresolved.append("请求的考核方案不在当前可查看范围内或不存在，已忽略方案条件")

        if raw_output.assessment_month is not None and raw_output.assessment_month.strip():
            month_str = raw_output.assessment_month.strip()
            if _YEAR_MONTH_RE.match(month_str):
                candidate["assessment_month"] = month_str
            else:
                unresolved.append(f"考核月份「{month_str}」格式无效（须为 YYYY-MM），已忽略月份条件")

        resolved_dept, dept_ok = _resolve_visible_department(raw_output.department_id, raw_output.department_name)
        if resolved_dept is not None:
            candidate["department_id"] = resolved_dept
        elif not dept_ok:
            unresolved.append("请求的部门不在当前可查看范围内或不存在，已忽略部门条件")

        if raw_output.keyword is not None and raw_output.keyword.strip():
            candidate["keyword"] = raw_output.keyword.strip()[:64]

        min_s = raw_output.min_score
        max_s = raw_output.max_score
        min_valid = min_s is not None and math.isfinite(min_s)
        max_valid = max_s is not None and math.isfinite(max_s)
        if min_s is not None and not min_valid:
            unresolved.append("最低分不是有效数字，已忽略")
            min_s = None
        if max_s is not None and not max_valid:
            unresolved.append("最高分不是有效数字，已忽略")
            max_s = None
        if min_s is not None and max_s is not None and min_s > max_s:
            unresolved.append("最低分大于最高分，已忽略分数区间条件")
        else:
            if min_s is not None:
                candidate["min_score"] = float(min_s)
            if max_s is not None:
                candidate["max_score"] = float(max_s)

        if raw_output.sort_by is not None:
            candidate["sort_by"] = raw_output.sort_by
        if raw_output.sort_order is not None:
            candidate["sort_order"] = raw_output.sort_order

        validated_query = ListAssessmentResultsQuery.model_validate(candidate)
        final_filter: dict[str, Any] = {}
        for field_name in (
            "scheme_id",
            "assessment_month",
            "department_id",
            "keyword",
            "min_score",
            "max_score",
            "sort_by",
            "sort_order",
        ):
            if field_name in candidate:
                val = getattr(validated_query, field_name)
                if isinstance(val, UUID):
                    final_filter[field_name] = str(val)
                else:
                    final_filter[field_name] = val

        explanation = raw_output.explanation.strip() or "已生成考核结果筛选建议，请核对后应用。"
        return final_filter, explanation, unresolved

    return ListFilterContextBundle(
        egress_payload=egress_payload,
        output_model=AssessmentResultsFilterProposal,
        validate_proposal=_validate,
    )


# ---------------------------------------------------------------------------
# <AiSummary> 规格：assessments.result（场景 record_summary，严格匿名化）
# ---------------------------------------------------------------------------


@ai_record_summary(
    "assessments.result",
    permission=ASSESSMENT_RESULT_READ,
    title="单条考核结果受限摘要",
    description=(
        "按当前用户数据范围重取单条月度考核结果明细，剥离工号、姓名与手机号并以匿名序号「员工 #1」代替，"
        "仅外发总分、排名、固化部门与逐指标计算步骤生成中文解读摘要。"
    ),
)
async def prepare_single_assessment_result_summary(
    deps: AiRunDeps,
    list_query: Mapping[str, Any] | None,
    record_id: object,
) -> RecordSummaryContextBundle:
    if list_query is not None or not isinstance(record_id, UUID):
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "assessments.result 摘要必须提供有效的 record_id",
            detail={"fields": [{"loc": ["body", "target"], "code": "invalid_target", "message": "必须提供 record_id"}]},
        )

    now = deps.now()
    async with (
        deps.platform_session_factory() as p_sess,
        open_tenant_session(
            deps.tenant_id,
            platform_session=p_sess,
            engine_pool=deps.engine_pool,
            now=now,
        ) as t_sess,
    ):
        if p_sess.in_transaction():
            await p_sess.rollback()
        async with t_sess.begin():
            await t_sess.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            detail = await results_service.load_scoped_assessment_result_detail(
                deps.tenant_context,
                t_sess,
                result_id=record_id,
                platform_session=p_sess,
                include_sensitive_fields=False,
            )

    # 严格匿名化外发载荷：绝不包含 employee_id / employee_no / employee_name / employee_phone
    anonymized_metrics: list[dict[str, Any]] = []
    for m in detail.metrics:
        safe_inputs = [
            {"label": ri.label, "value": ri.value}
            for ri in m.raw_inputs
            if ri.column_name.lower() not in _IDENTITY_INPUT_COLUMNS
        ]
        safe_steps = [
            {
                "step_no": s.step_no,
                "op_label": s.op_label,
                "description": s.description,
                "output_value": s.output_value,
            }
            for s in m.calculation_steps
        ]
        anonymized_metrics.append(
            {
                "metric_code": m.metric_code,
                "metric_name": m.metric_name,
                "achievement_rate": m.achievement_rate,
                "unclamped_score": m.unclamped_score,
                "final_metric_score": m.final_metric_score,
                "weight": m.weight,
                "weighted_score": m.weighted_score,
                "raw_inputs": safe_inputs,
                "calculation_steps": safe_steps,
            }
        )

    egress_payload: dict[str, Any] = {
        "page_key": "assessments.result",
        "record_count": 1,
        "record": {
            "employee_label": "员工 #1",
            "scheme_code": detail.scheme_code,
            "scheme_name": detail.scheme_name,
            "assessment_month": detail.assessment_month,
            "department_name": detail.department_name,
            "is_current_batch": detail.is_current_batch,
            "total_score": detail.total_score,
            "rank": detail.rank,
            "department_rank": detail.department_rank,
            "formula_version_no": detail.formula_version.version_no,
            "formula_effective_month": detail.formula_version.effective_month,
            "metrics": anonymized_metrics,
        },
    }
    return RecordSummaryContextBundle(egress_payload=egress_payload, record_count=1)
