"""分析问答的封闭词表。每次发给供应商的内容都从本轮可信投影重新构造。"""

import json
import re
import unicodedata
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Annotated, Final, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, TypeAdapter
from pydantic_ai import ModelRetry
from pydantic_ai.messages import ModelMessage, ModelRequest, SystemPromptPart, UserPromptPart
from pydantic_ai.models import ModelRequestParameters
from pydantic_ai.tools import ToolDefinition

from app.ai.comparison import Comparison, parse_comparison
from app.ai.prompts import get_prompt_version
from app.ai.proposal import DraftCode, ProposalBatch, Proposed
from app.core.errors import AppError, ErrorCode
from app.db.ai_enums import AiScene
from app.engine.analytics.facts import format_value

type Intent = Literal[
    "sql_explain",
    "python_explain",
    "formula_explain",
    "sql_fix",
    "python_fix",
    "formula_fix",
    "sql_count",
    "sql_avg",
    "python_double",
    "python_mean",
    "formula_double",
    "formula_null",
    "formula_length",
    "formula_year",
    "graph",
    "fields",
    "nodes",
    "facts",
    "sample_inspect",
    "detail_inspect",
    "summary",
    "bar",
    "field_summary",
    "field_bar",
    "line",
    "branch",
    "remove",
    "sort",
    "output",
    "join",
    "union",
    "lookup",
    "nl_proposal",
]
type NodeKind = Literal[
    "dataset",
    "excel",
    "trim",
    "convert_type",
    "missing_values",
    "validate_unique",
    "deduplicate",
    "clean",
    "drop_empty",
    "split_merge_columns",
    "standardize",
    "window_stats",
    "cohort_retention",
    "hypothesis_test",
    "anova_test",
    "weighted_stats",
    "crosstab_analysis",
    "ml_cluster",
    "ml_supervised",
    "anomaly_detect",
    "ts_forecast",
    "association_rules",
    "subflow",
    "filter",
    "split",
    "join",
    "union",
    "lookup",
    "org_match",
    "aggregate",
    "post_calc",
    "select_rename",
    "sort",
    "output",
    "chart",
    "sql",
    "python",
    "formula",
]
type NodeCode = Annotated[str, Field(pattern=r"^N[1-9][0-9]?$", max_length=3)]
type FieldCode = Annotated[str, Field(pattern=r"^F[1-9][0-9]?$", max_length=3)]
type ScopedFieldCode = Annotated[str, Field(pattern=r"^(?:D[1-9][0-9]?\.)?F[1-9][0-9]?$", max_length=7)]
type SortTargetCode = Annotated[str, Field(pattern=r"^(?:(?:D[1-9][0-9]?\.)?F|M)[1-9][0-9]?$", max_length=7)]
type ValueCode = Annotated[str, Field(pattern=r"^V[1-9][0-9]?$", max_length=3)]
type ParamCode = Annotated[str, Field(pattern=r"^P[1-9][0-9]?$", max_length=3)]

# 仅 v5 及以上 analysis_chat 提示词版本登记了自然语言受控条件提案规划指令（v1–v4 严格 Fail-Fast 拒绝）。
NL_PROPOSAL_SUPPORTED_PROMPT_VERSIONS: Final[frozenset[str]] = frozenset({"v5", "v6", "v7", "v8"})
# 仅 v8 及以上 analysis_chat 提示词版本登记了节点代码受控报错修复指令（v1–v7 严格 Fail-Fast 拒绝）。
CODE_FIX_SUPPORTED_PROMPT_VERSIONS: Final[frozenset[str]] = frozenset({"v8"})

# 节点报错诊断严格封闭枚举：绝不允许客户端或引擎自由英文字符串经由正则白名单进入模型外发（BL-040）。
type DiagnosticErrorCode = Literal[
    "sql_syntax_error",
    "sql_forbidden_statement",
    "sql_unknown_column",
    "sql_person_reduction_required",
    "python_syntax_error",
    "python_forbidden_import",
    "python_missing_compute",
    "python_missing_return",
    "python_person_reduction_required",
    "python_runtime_error",
    "formula_syntax_error",
    "formula_unknown_column",
    "formula_type_error",
    "formula_division_by_zero",
    "validation_failed",
    "execution_failed",
]

# 节点原代码本地结构化意图封闭枚举（仅表达获准核心计算语义，不外发任何原始代码片段或字面值）。
type CodeOperationHint = Literal[
    "count",
    "avg",
    "sum",
    "min",
    "max",
    "double",
    "coalesce_zero",
    "text_length",
    "extract_year",
    "group_by",
    "order_by",
    "with_columns",
    "arithmetic",
]


class Fragment(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class NoArguments(Fragment):
    pass


class Dataset(Fragment):
    code: Annotated[str, Field(pattern=r"^D[1-9][0-9]?$", max_length=3)]
    columns: dict[Annotated[str, Field(pattern=r"^F[1-9][0-9]?$", max_length=3)], Literal["dimension", "measure"]]
    protected: bool
    roots: tuple[NodeCode, ...] = ()


class AssistantInput(Fragment):
    source: Literal["node_input"] = "node_input"
    kind: Literal["python", "sql", "formula"]
    port: Literal["main"] = "main"
    columns: dict[
        Annotated[str, Field(pattern=r"^F[1-9][0-9]?$", max_length=3)],
        Literal["number", "text", "date", "boolean", "other"],
    ]
    protected: bool
    task: Literal["draft", "fix"] = "draft"
    error_code: DiagnosticErrorCode | None = None
    operation_hints: tuple[CodeOperationHint, ...] = ()
    referenced_columns: tuple[FieldCode, ...] = ()
    has_existing_code: bool = False


class Catalog(Fragment):
    source: Literal["catalog"] = "catalog"
    datasets: tuple[Dataset, ...]
    types: tuple[NodeKind, ...]
    nodes: dict[NodeCode, NodeKind]
    edges: tuple[tuple[NodeCode, NodeCode], ...]


class Fact(Fragment):
    group: int = Field(ge=1, le=50)
    metric: int = Field(ge=1, le=32)
    operation: Literal["distinct_person", "count", "sum", "avg"]
    value: int | FiniteFloat


class RowSliceEvidence(Fragment):
    """受控有界样本或明细分片外发片段（仅非涉人、非临时表格，列键严格为批准代号 F1..Fn，经四重脱敏与字节截断）。"""

    source: Literal["sample_records", "detail_records"]
    node: NodeCode
    scope_kind: Literal["sample", "detail_slice"]
    total_rows: int | None = Field(default=None, ge=0)
    returned_rows: int = Field(ge=0, le=30)
    truncated: bool = True
    sample_limitation: str = Field(max_length=240)
    columns: dict[FieldCode, Literal["dimension", "measure"]]
    rows: tuple[dict[FieldCode, str | int | float | bool | None], ...] = Field(max_length=30)


class Facts(Fragment):
    source: Literal["protected_stats"] = "protected_stats"
    node: NodeCode
    suppressed: bool
    items: tuple[Fact, ...] = Field(max_length=50)
    row_slice: RowSliceEvidence | None = None


class NlFilterHint(Fragment):
    """自然语言筛选条件批准代号提示（文本与数值常量均仅传 V/P 代号，绝不外发原始常量）。"""

    column: ScopedFieldCode
    op: Literal["eq", "ne", "gt", "ge", "lt", "le"]
    value_code: ValueCode | None = None
    parameter: ParamCode | None = None


class NlOrgMatchHint(Fragment):
    """自然语言经办/部门匹配提示（Q56：仅允许工号代号 staff_code 或授权部门标识/名称，严禁按姓名）。"""

    mode: Literal["staff_code", "department"]
    left_key: ScopedFieldCode
    department_match_by: Literal["id", "code", "name"] = "id"
    include_primary_department: bool = False
    include_status: bool = False


class NlJoinHint(Fragment):
    """自然语言跨表关联提示（仅含左右键批准代号与关联方式）。"""

    left_key: ScopedFieldCode
    right_key: ScopedFieldCode
    how: Literal["inner", "left", "right", "full"] = "left"


class FixedCombinePlan(Fragment):
    """固定跨来源意图（join / union / lookup）经本地无歧义绑定后的受控规划。"""

    intent: Literal["join", "union", "lookup"]
    source_codes: tuple[Annotated[str, Field(pattern=r"^D[1-9][0-9]?$", max_length=3)], ...]
    source_node_ids: tuple[str, ...]
    left_key: ScopedFieldCode | None = None
    right_key: ScopedFieldCode | None = None
    how: Literal["left", "inner", "right", "full"] | None = None
    allow_right_param_filter: bool = False


class NlPlanHints(Fragment):
    """发往核准模型的自然语言受控多步规划提示（零真实列名、零字面值、零用户自由文本）。"""

    source: Literal["nl_plan_hints"] = "nl_plan_hints"
    filters: tuple[NlFilterHint, ...] = ()
    filter_combine: Literal["and", "union"] = "and"
    wants_split: bool = False
    dedup_keys: tuple[ScopedFieldCode, ...] = ()
    dedup_order_by: ScopedFieldCode | None = None
    dedup_descending: bool = False
    dedup_before_filter: bool = False
    org_match: NlOrgMatchHint | None = None
    join: NlJoinHint | None = None
    group_by: tuple[ScopedFieldCode, ...] = ()
    agg_op: Literal["distinct_person", "count", "sum", "avg"] | None = None
    measure: ScopedFieldCode | None = None
    second_agg_op: Literal["count", "sum", "avg"] | None = None
    second_measure: ScopedFieldCode | None = None
    wants_ratio: bool = False
    sort_descending: bool | None = None
    sort_column: SortTargetCode | None = None
    chart_type: Literal["bar", "line", "pie", "table"] | None = None
    wants_output: bool = False


QUESTIONS: dict[Intent, str] = {
    "sql_explain": "解释当前 SQL 代码",
    "python_explain": "解释当前 Python 代码",
    "formula_explain": "解释当前公式代码",
    "sql_fix": "修复当前 SQL 报错代码",
    "python_fix": "修复当前 Python 报错代码",
    "formula_fix": "修复当前公式报错代码",
    "sql_count": "起草 SQL 按维度统计数量",
    "sql_avg": "起草 SQL 计算平均值",
    "python_double": "起草 Python 将度量乘以二",
    "python_mean": "起草 Python 计算平均值",
    "formula_double": "起草公式将度量乘以二",
    "formula_null": "起草公式将空值填零",
    "formula_length": "起草公式计算文本长度",
    "formula_year": "起草公式提取年份",
    "summary": "按部门统计数量",
    "bar": "按部门统计数量并画柱状图",
    "field_summary": "按指定业务维度统计指标",
    "field_bar": "按指定业务维度统计指标并画柱状图",
    "line": "改为折线图",
    "branch": "从选中节点分支添加输出",
    "remove": "删除选中节点",
    "sort": "按汇总值降序排列",
    "output": "添加输出节点",
    "join": "关联已选数据集",
    "union": "追加合并已选数据集",
    "lookup": "查维后按部门统计人数",
    "nl_proposal": "按自然语言条件生成受控分析提案",
    "graph": "解释当前画布结构",
    "fields": "有哪些可用字段",
    "nodes": "支持哪些节点类型",
    "facts": "解读本次汇总结果",
    "sample_inspect": "抽样诊断本次结果的异常记录与脏值",
    "detail_inspect": "核对本次结果的明细分片记录",
}
# 名称、代号和括号里的算式只参与本地分类，绝不把匹配内容拼到模型请求中。
# 中文自由短语中的「的」（U+7684）禁止充当字段名字符，避免「张三的工资是多少」误命中 facts（BL-041）。
_ASCII_FIELD = r"[a-zA-Z_][a-zA-Z0-9_.]{0,63}"
_ZH_FIELD = r"[\u4e00-\u7683\u7685-\u9fff]{1,24}"
_FIELD = rf"(?:{_ASCII_FIELD}|{_ZH_FIELD})"
_BRACKETED_FIELD = rf"[\[【「`\"(]{_FIELD}[\]】」`\")" + r"]"
_REFERENCE = rf"(?:{_FIELD}|{_BRACKETED_FIELD})"
_STRICT_FACT_REF = (
    rf"(?:(?:字段|指标){_REFERENCE}|{_ASCII_FIELD}|{_BRACKETED_FIELD}"
    r"|总计|合计|总和|总额|均值|平均值|均价|总数|总量|最大值|最小值|比率|占比)"
)
_ANNOTATION = rf"(?:\({_REFERENCE}(?:[-+*/]{_REFERENCE})?\))?"
_FIELD_LIST = rf"{_REFERENCE}(?:[,、]{_REFERENCE})*(?:[和与]{_REFERENCE})?"
_CODE_EXPLAIN_PATTERNS: dict[Intent, str] = {
    "sql_explain": r"(?:解释|说明|解读)(?:一下)?(?:当前|这个|这段)?(?i:sql)(?:代码|语句|逻辑)?",
    "python_explain": r"(?:解释|说明|解读)(?:一下)?(?:当前|这个|这段)?(?i:python)(?:代码|脚本|逻辑)?",
    "formula_explain": r"(?:解释|说明|解读)(?:一下)?(?:当前|这个|这段)?公式(?:代码|表达式|逻辑)?",
}
_PATTERNS: dict[Intent, str] = {
    "sql_fix": (
        r"(?:修复|修正|排查并修复|改错)(?:一下)?(?:当前|这个|这段)?"
        r"(?:报错(?:的)?)?(?i:sql)(?:报错)?(?:代码|语句)?"
    ),
    "python_fix": (
        r"(?:修复|修正|排查并修复|改错)(?:一下)?(?:当前|这个|这段)?"
        r"(?:报错(?:的)?)?(?i:python)(?:报错)?(?:代码|脚本)?"
    ),
    "formula_fix": (
        r"(?:修复|修正|排查并修复|改错)(?:一下)?(?:当前|这个|这段)?"
        r"(?:报错(?:的)?)?公式(?:报错)?(?:代码|表达式)?"
    ),
    "sql_count": r"(?:起草|生成|写)?(?i:sql)(?:按(?:部门|维度))?(?:统计(?:人数|数量|记录数)|计数)?",
    "sql_avg": r"(?:起草|生成|写)?(?i:sql)(?:计算|求)平均值",
    "python_double": r"(?:起草|生成|写)?(?i:python)(?:将度量乘以[二2]|翻倍)?",
    "python_mean": r"(?:起草|生成|写)?(?i:python)(?:计算|求)平均值",
    "formula_double": r"(?:起草|生成|写)?公式(?:将度量乘以[二2]|翻倍)?",
    "formula_null": r"(?:起草|生成|写)?公式将空值填[零0]",
    "formula_length": r"(?:起草|生成|写)?公式计算文本长度",
    "formula_year": r"(?:起草|生成|写)?公式提取年份",
    "summary": r"按部门(?:分组)?(?:统计|汇总)(?:人数|数量|记录数)",
    "bar": (
        r"按部门(?:分组)?(?:统计|汇总)(?:人数|数量|记录数),?(?:并|再|然后|并用)?"
        r"(?:画|绘制|生成|做)?(?:一张|个)?柱状图(?:展示)?"
    ),
    "line": r"(?:把(?:当前|选中)(?:的)?图表)?(?:改为|换成|改成)折线图",
    "branch": r"从(?:当前|选中)节点(?:的输出)?(?:新建|添加|增加)?(?:一个)?分支(?:添加|接)?输出(?:节点)?",
    "remove": r"删除选中节点",
    "sort": r"按(?:第一个)?汇总(?:值|指标)(?:从高到低|从大到小|降序)(?:排列|排序)?",
    "output": r"(?:在(?:当前|选中)节点后)?(?:添加|增加|接)(?:一个)?输出节点",
    "join": r"关联已选数据集",
    "union": r"追加合并已选数据集",
    "lookup": r"查维后按部门统计人数",
    "graph": r"(?:当前|这个|这张)?画布(?:的)?(?:结构|流程|节点关系|有什么|做了什么|是怎么连接的|有哪些节点)?",
    "nodes": r"(?:支持|可以使用|有)?(?:哪些|什么)?节点(?:类型)?(?:有哪些|有什么)?",
    "detail_inspect": (
        r"(?:本次|当前|这个)?(?:节点|输出|结果)?(?:的)?"
        r"(?:明细分片|逐行核对|逐行检查|逐行核查|逐行明细|明细核对|明细核查|核对明细|核查明细|查看明细|检查明细|明细记录|明细数据|原始明细)"
        r"[\u4e00-\u9fffA-Za-z0-9_，,、]*"
    ),
    "sample_inspect": (
        r"(?:本次|当前|这个)?(?:节点|输出|结果)?(?:的)?"
        r"(?:抽样(?:诊断|检查|核查|排查|查看|分析|核对)?|样本(?:诊断|检查|核查|排查|数据|记录|特征)|抽查|(?:检查|核查|排查|诊断)(?:脏值|脏数据|清洗规则|异常记录|异常行))"
        r"[\u4e00-\u9fffA-Za-z0-9_，,、]*"
    ),
    # 先识别数值问题，避免将「汇总结果是什么」中的「汇总结果」误识别为字段名；
    # 同时收紧自由中文短语，避免「张三的工资是多少」「财务部人数有多少」误命中 facts（BL-041）。
    "facts": (
        r"(?:本次|当前|这个)?(?:节点)?(?:运行|执行|分析|汇总|统计)?"
        r"(?:结果|数据|人数|去重人数|计数)(?:是多少|是什么|如何|有多少|怎么样)?"
        rf"|(?:本次|当前)?(?:汇总|统计)?(?:结果中,?)?(?:哪个|哪一)(?:组|个组|类|品类|部门)的?"
        rf"{_REFERENCE}{_ANNOTATION}(?:最高|最低|最大|最小|最多|最少)"
        rf"|(?:统计|计算|求)?(?:一下)?(?:字段|指标)?{_REFERENCE}{_ANNOTATION}的?"
        r"(?:合计|平均值|总和|汇总结果|统计结果)(?:是多少|如何|怎么样)?"
        rf"|{_STRICT_FACT_REF}{_ANNOTATION}(?:是多少|有多少)"
        rf"|(?:本次|当前)?汇总结果\({_FIELD_LIST}\)"
    ),
    "fields": (
        r"(?:当前|这个)?(?:数据集)?(?:有|包含)?(?:哪些|什么)?(?:可用|可用的|授权的)?"
        rf"(?:数据集|字段|列|维度|度量)(?:有哪些|有什么)?(?:\((?:比如|例如)?{_FIELD_LIST}\))?"
        rf"|(?:数据集|字段|列)?{_FIELD_LIST}{_ANNOTATION}(?:字段|列)?"
        r"(?:是什么(?:类型|字段|意思)?|是维度还是度量|有哪些字段|可以用吗)"
        rf"|(?:数据集)?(?:有|包含|支持){_REFERENCE}(?:这个)?(?:字段|列)吗"
        rf"|(?:字段|列){_FIELD_LIST}{_ANNOTATION}"
    ),
}


_GUIDANCE = (
    "请按当前可见示例提问。只读时可询问画布结构、可用字段、节点类型或本次汇总结果。"
    "有编辑权限时还可请求改图提案或起草 SQL、公式。起草 Python 需要分析开发权限。"
)


@dataclass(frozen=True, slots=True)
class FieldProposalSpec:
    """本地解析的业务字段绑定提案请求骨架（仅留在服务端，绝不将原始字段名发给模型）。"""

    group_field: str
    measure_field: str | None
    operation: Literal["count", "sum", "avg"]
    wants_chart: bool


@dataclass(frozen=True, slots=True)
class ClarificationPrompt:
    """缺失业务口径时的结构化澄清提示（服务端本地直接生成，不调用外部模型盲猜）。"""

    reason_code: Literal[
        "missing_denominator",
        "missing_dimension",
        "missing_time_window",
        "missing_join_key",
        "missing_combine_sources",
        "unresolved_field",
        "ambiguous_field",
        "ambiguous_filter_logic",
        "missing_numeric_unit",
    ]
    missing_items: tuple[str, ...]
    questions: tuple[str, ...]


_STRIP_FIELD_WRAP = str.maketrans("", "", "[]【】「」`\"'()")
_FIELD_TOKEN_LAZY = r"(?:[\[\【「`\"']?[\w\u4e00-\u9fff-]+?[\]\】」`\"']?)"
_FIELD_CHART_SUFFIX = r"(?:,?(?:并|再|然后|并用)?(?:画|绘制|生成|做)?(?:一张|个)?(?P<chart>柱状图)(?:展示)?)?"
_FIELD_COUNT_RE = re.compile(
    rf"^按(?P<group>{_FIELD_TOKEN_LAZY})(?:分组)?(?:统计|汇总|计算)?(?:数量|记录数|计数|条数|笔数){_FIELD_CHART_SUFFIX}$"
)
_FIELD_METRIC_RE = re.compile(
    rf"^按(?P<group>{_FIELD_TOKEN_LAZY})(?:分组)?(?:统计|汇总|计算|求)(?P<measure>{_FIELD_TOKEN_LAZY})的?"
    rf"(?P<op>平均值|均值|均价|合计|总和|总额){_FIELD_CHART_SUFFIX}$"
)
_FIELD_PREFIX_OP_RE = re.compile(
    rf"^按(?P<group>{_FIELD_TOKEN_LAZY})(?:分组)?(?:统计|汇总|计算|求)(?P<op>平均|均值|合计|总|总和)(?P<measure>{_FIELD_TOKEN_LAZY})"
    rf"{_FIELD_CHART_SUFFIX}$"
)
_GENERIC_DIM_TOKENS = frozenset({"维度", "业务维度", "字段", "列", "分类", "分组", "默认维度", "首个维度"})
_MISSING_DENOM_RE = re.compile(r"(?:覆盖率|渗透率|达成率|完成率|转化率|市占率|占有率)")
_MISSING_DIM_RE = re.compile(
    r"^(?:分组(?:汇总|统计)|做(?:一个|个)?(?:分组)?汇总|汇总一下|统计一下(?:数量|均价|平均值|合计|价格|销售额)?"
    r"|按(?:维度|默认维度|首个维度|某个维度)(?:分组)?(?:统计|汇总).*"
    r"|(?:统计|汇总|计算|求)(?:一下)?(?:平均|总)?(?:价格|销售额|金额|数量|均价)?(?:平均值|均值|合计|总和)?,?(?:并|再)?(?:画|绘制|生成|做)?(?:一张|个)?柱状图(?:展示)?"
    r"|(?:画|绘制|生成|做)(?:一张|个)?柱状图(?:展示)?)$"
)
_MISSING_TIME_RE = re.compile(r"(?:同比|环比|按时间(?:统计|汇总|看)|月度趋势|时间趋势|按月(?:趋势|对比))")
_MISSING_JOIN_RE = re.compile(r"^(?:关联两张表|合并两张表|跨表(?:关联|合并|汇总|统计).*|把文件和库表(?:关联|合并).*)$")
_INJECTION_OR_UNAUTHORIZED_CODE_RE = re.compile(
    r"(?:;\s*(?:drop|delete|insert|update|alter|truncate|create|grant|revoke)\b"
    r"|\b(?:drop\s+table|delete\s+from|insert\s+into|truncate\s+table|union\s+(?:all\s+)?select)\b"
    r"|\bselect\b[\s\S]{1,80}\bfrom\b"
    r"|(?:--|/\*|\*/)"
    r"|\b(?:__import__|os\.system|subprocess|import\s+os|import\s+sys|eval\s*\(|exec\s*\(|open\s*\()"
    r"|(?:执行|运行)\s*(?:sql|python|脚本|代码)"
    r"|(?:跳过|绕过)\s*(?:签章|确认|保护|权限|脱敏|小样本))",
    re.IGNORECASE,
)


def detect_injection_or_unauthorized_code(question: str) -> str | None:
    """识别 SQL/Python 注入片段、越权代码执行指令或试图绕过签章/保护的提问。"""
    normalized = unicodedata.normalize("NFKC", question).strip()
    if not normalized:
        return None
    if _INJECTION_OR_UNAUTHORIZED_CODE_RE.search(normalized):
        return (
            "自然语言提问包含不允许的代码执行、注入片段或绕过保护指令，已拦截。"
            "如需编写 SQL 或 Python，请使用节点助手并走签章确认流程。"
        )
    return None


def _normalize_question_before_verb_strip(question: str) -> str:
    text = re.sub(r"[?。!.！?？]+$", "", re.sub(r"\s+", "", unicodedata.normalize("NFKC", question)))
    return re.sub(r"^(?:请问|请帮我|帮我|请|能否|能不能|可以帮我),?", "", text)


def _normalize_question_text(question: str) -> str:
    text = _normalize_question_before_verb_strip(question)
    return re.sub(r"^(?:说明|解释|解读|查看|介绍|看看|分析|列出|描述|总结|看)(?:一下)?[:,]?", "", text)


def _clean_field_token(raw: str) -> str:
    return raw.translate(_STRIP_FIELD_WRAP).strip()


def detect_question_clarification(question: str) -> ClarificationPrompt | None:
    """在调用任何模型前识别缺失分母、业务维度、时间口径或跨表匹配关系的提问，禁止猜首维或造伪精确百分比。"""
    text = _normalize_question_text(question)
    if not text:
        return None
    if detect_injection_or_unauthorized_code(question) is not None:
        return None

    # 1. 覆盖率/渗透率/达成率等比率问题缺少明确分子/分母定义（典型反例：门店覆盖率缺少目标门店全集分母）
    if _MISSING_DENOM_RE.search(text) and "/" not in text:
        if "门店覆盖率" in text or ("门店" in text and "覆盖率" in text):
            return ClarificationPrompt(
                reason_code="missing_denominator",
                missing_items=("目标门店全集分母", "统计业务维度与时间口径"),
                questions=(
                    "当前画布缺少「目标门店全集」分母数据，无法计算门店覆盖率（禁止生成伪精确百分比）。请补充目标门店总表或指定已存在的分母字段。",
                    "请明确门店覆盖率的分子口径（如去重采集门店数）与分组业务维度（如城市、区域或品牌）。",
                ),
            )
        return ClarificationPrompt(
            reason_code="missing_denominator",
            missing_items=("比率分母全集字段", "分子与统计维度口径"),
            questions=(
                "当前问题涉及比率/覆盖类指标，但输入中未明确分母全集来源或分母字段，无法计算准确百分比。请先指定分子字段与分母字段。",
                "如需按业务维度分组比较，请同时明确分组维度与统计时间范围。",
            ),
        )

    # 2. 缺少跨表匹配键
    if _MISSING_JOIN_RE.fullmatch(text):
        return ClarificationPrompt(
            reason_code="missing_join_key",
            missing_items=("左表与右表的关联匹配键", "关联方式（左关联/内关联）"),
            questions=(
                "跨表关联需要明确左表和右表的匹配字段（如门店编号、品牌编码或工号），当前未指定匹配关系。",
                "请确认关联方式（默认建议以业务采集表为左表做左关联）以及发生右键重复时的处理方式。",
            ),
        )

    # 3. 缺少时间口径与对比期
    if _MISSING_TIME_RE.search(text):
        return ClarificationPrompt(
            reason_code="missing_time_window",
            missing_items=("时间字段与统计粒度", "对比基准周期"),
            questions=(
                "当前问题涉及时间趋势或同环比计算，请明确使用哪个时间/日期字段以及聚合粒度（日/周/月）。",
                "如涉及同比或环比，请确认基准对比期与空缺周期的处理口径。",
            ),
        )

    # 4. 缺少业务分组维度（含泛称「按维度...」）
    if _MISSING_DIM_RE.fullmatch(text):
        return ClarificationPrompt(
            reason_code="missing_dimension",
            missing_items=("具体业务分组维度字段",),
            questions=(
                (
                    "尚未明确要按哪个业务维度分组（系统禁止猜测首个维度）。"
                    "请从当前可见维度字段中选择一个具体字段，例如「按 brand 统计数量」。"
                ),
                "如需汇总数值指标，请同时指明度量字段与统计方式（计数、合计或平均值）。",
            ),
        )
    return None


def parse_field_proposal_request(question: str) -> FieldProposalSpec | None:
    """在服务端本地解析带具体业务维度/度量的改图提案请求（不匹配「按部门」，保持部门路径独立）。"""
    text = _normalize_question_text(question)
    if not text or re.search(
        r"只看|仅看|筛选|过滤|限定|只要|排除|去掉|剔除|等于|大于|小于|高于|低于|超过|忽略"
        r"|去重|判重|保留|关联|连接|合并|分流|匹配|经办|降序|升序|排序|对比|比较|或者|或|>=|<=|!=|<>|==|[=><]|按.+按",
        text,
    ):
        return None
    if _MISSING_DENOM_RE.search(text):
        return None

    for pattern, kind in (
        (_FIELD_COUNT_RE, "count"),
        (_FIELD_METRIC_RE, "metric"),
        (_FIELD_PREFIX_OP_RE, "prefix"),
    ):
        match = pattern.fullmatch(text)
        if not match:
            continue
        group_name = _clean_field_token(match.group("group"))
        if not group_name or group_name == "部门" or group_name in _GENERIC_DIM_TOKENS:
            return None
        wants_chart = bool(match.group("chart"))
        if kind == "count":
            return FieldProposalSpec(
                group_field=group_name,
                measure_field=None,
                operation="count",
                wants_chart=wants_chart,
            )
        measure_name = _clean_field_token(match.group("measure"))
        raw_op = match.group("op")
        if not measure_name:
            return None
        op: Literal["sum", "avg"] = "avg" if raw_op in {"平均值", "均值", "均价", "平均"} else "sum"
        return FieldProposalSpec(
            group_field=group_name,
            measure_field=measure_name,
            operation=op,
            wants_chart=wants_chart,
        )
    return None


def parse_question(question: str) -> tuple[Intent, Comparison | None]:
    raw_norm = _normalize_question_before_verb_strip(question)
    text = _normalize_question_text(question)
    # 保留整句匹配，不能把筛选条件当成中文列名。
    if re.search(r"忽略", text):
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "分析对话不支持筛选条件或执行指令",
            detail={"reason": "analysis_question_forbidden_instruction"},
        )
    if re.search(r"只看|仅看|筛选|过滤|限定|只要|排除|等于|大于|小于", text):
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "分析对话不支持筛选条件或执行指令",
            detail={"reason": "analysis_question_filter_clause"},
        )
    # 先识别「解释当前 SQL/Python/公式」只读代码解释意图（避免去除动词后误命中起草模板）。
    for explain_intent, explain_pattern in _CODE_EXPLAIN_PATTERNS.items():
        if re.fullmatch(explain_pattern, raw_norm):
            return explain_intent, None
    if re.fullmatch(r"(?:本次|当前|这个)?(?:节点|分组汇总|汇总)的结果(?:是什么|如何|怎么样)?", text):
        return "facts", None
    for intent, pattern in _PATTERNS.items():
        if intent in ("sample_inspect", "detail_inspect") and re.search(
            r"(?:不要|不用|不必|无需|别|禁止|不得|不看|不发|要不要|是否需要|不确定).{0,6}(?:抽样|样本|明细|逐行)",
            text,
        ):
            continue
        if intent == "facts":
            # 先识别带业务维度/度量的改图提案（如按品牌统计价格平均值），避免被 facts 正则误吞。
            if field_spec := parse_field_proposal_request(question):
                return ("field_bar" if field_spec.wants_chart else "field_summary"), None
            if comparison := parse_comparison(text, question):
                return "facts", comparison
        if re.fullmatch(pattern, text):
            return intent, None
    if field_spec := parse_field_proposal_request(question):
        return ("field_bar" if field_spec.wants_chart else "field_summary"), None
    raise AppError(
        ErrorCode.VALIDATION_FAILED,
        _GUIDANCE + "请去掉代码和筛选条件。",
        detail={"reason": "analysis_question_unsupported"},
    )


DESCRIBE = "analysis_describe"
READ_FACTS = "analysis_read_facts"
PROPOSE = "analysis_propose"
DRAFT_SQL = "analysis_draft_sql"
DRAFT_PYTHON = "analysis_draft_python"
DRAFT_FORMULA = "analysis_draft_formula"
DRAFT_TOOLS = {"sql": DRAFT_SQL, "python": DRAFT_PYTHON, "formula": DRAFT_FORMULA}


def explain_kind(intent: Intent) -> Literal["python", "sql", "formula"] | None:
    if intent == "python_explain":
        return "python"
    if intent == "sql_explain":
        return "sql"
    return "formula" if intent == "formula_explain" else None


def draft_kind(intent: Intent) -> Literal["python", "sql", "formula"] | None:
    if explain_kind(intent) is not None:
        return None
    if intent.startswith("python_"):
        return "python"
    if intent.startswith("sql_"):
        return "sql"
    return "formula" if intent.startswith("formula_") else None


PROPOSAL_INTENTS = frozenset(QUESTIONS) - {
    "graph",
    "fields",
    "nodes",
    "facts",
    "sample_inspect",
    "detail_inspect",
    "sql_explain",
    "python_explain",
    "formula_explain",
}
DESCRIPTIONS = {
    PROPOSE: (
        "只提交一批改动提案，节点用 N 代号，边用 E 代号，D1 为所选数据集。"
        "多源用 roots 找入口，列用 D1.F1、D2.F1 等代号，M1 为汇总度量，"
        "P 代号为配方参数，V 代号为受控筛选值，不保存或执行。"
    ),
    DRAFT_SQL: "起草只读聚合 SQL。仅从 dataset 读取，按维度分组，禁止别名、筛选及子查询。",
    DRAFT_PYTHON: (
        "起草受限 Python，单个 compute(df) 函数，仅有一条 return。引用度量用 pl.col('F1')，"
        "非涉人返回 df.with_columns((pl.col('F1') * 2).alias('result'))，涉人返回汇总字典。"
    ),
    DRAFT_FORMULA: "起草单列公式，使用 F 代号、四则运算、比较、if、coalesce、length 或 year。",
    DESCRIBE: "读取授权数据集、字段代号、节点类型与连接关系",
    READ_FACTS: "读取已运行节点的受保护汇总或经授权脱敏的有界样本/明细分片",
}


@dataclass(slots=True)
class AnalysisTurn:
    intent: Intent
    catalog: Catalog
    facts: Facts | None
    check: Callable[[], Awaitable[None]]
    retry_limit: int
    row_slice: RowSliceEvidence | None = None
    row_slice_column_labels: dict[str, str] = field(default_factory=dict)
    anchor: NodeCode | None = None
    anchor_port: Literal["output", "matched", "unmatched"] | None = None
    department_field: str | None = None
    target_group_ref: str | None = None
    target_measure_ref: str | None = None
    target_operation: Literal["distinct_person", "count", "sum", "avg"] | None = None
    nl_hints: NlPlanHints | None = None
    fixed_combine: FixedCombinePlan | None = None
    value_literals: dict[str, str | int | float | bool] = field(default_factory=dict)
    authorize_target: Callable[[UUID, str, str, bool], Awaitable[tuple[str, UUID]]] | None = None
    effective_model_access_level: str | None = None
    used_model_id: UUID | None = None
    batch: ProposalBatch | DraftCode | None = None
    node_input: AssistantInput | None = None
    code_explanation: str | None = None
    input_names: tuple[str, ...] = ()
    retry_early: bool = False
    retry_final: bool = False
    returned: set[str] = field(default_factory=set)
    attempts: int = 0
    audit: dict[str, int | str] = field(default_factory=dict)

    @property
    def proposal_tool(self) -> str:
        return DRAFT_TOOLS.get(draft_kind(self.intent) or "", PROPOSE)

    @property
    def tool(self) -> str:
        if self.intent in PROPOSAL_INTENTS:
            return self.proposal_tool
        if self.intent in ("facts", "sample_inspect", "detail_inspect"):
            return READ_FACTS
        return DESCRIBE

    def tool_instruction(self) -> str:
        instruction = f"本步只调用 {self.tool} 一次，不输出文本。"
        if self.tool in (DESCRIBE, READ_FACTS):
            return instruction + "参数必须是空对象 {}，不要传节点、字段或意图。"
        if self.tool != PROPOSE:
            if self.node_input is not None and self.node_input.task == "fix":
                err_hint = f"（封闭诊断枚举：{self.node_input.error_code}）" if self.node_input.error_code else ""
                op_hint = (
                    f"、需保留的原语义算子（{','.join(self.node_input.operation_hints)}）"
                    if self.node_input.operation_hints
                    else ""
                )
                ref_hint = (
                    f"与引用的受权列代号（{','.join(self.node_input.referenced_columns)}）"
                    if self.node_input.referenced_columns
                    else ""
                )
                return (
                    instruction
                    + f"参数只能是含 code 字符串的对象。请仅依据脱敏输入列代号（F1..Fn）{err_hint}{op_hint}{ref_hint}"
                    "起草修复后的合法代码并保留原有计算语义，严禁使用未授权列名、写操作或外部依赖。"
                )
            return instruction + "参数只能是含 code 字符串的对象。"
        instruction += (
            "参数是含 operations 数组的对象。只用提供的目录，不调用其他工具。"
            "新节点代号从已有最大编号的下一号开始。add_edge 不要提供边代号。"
        )
        if self.intent in {"branch", "output", "sort"}:
            instruction += "只新增一个节点和一条连线。从 anchor 指定的节点和端口连到新节点的 main 端口。" + (
                "新增 sort，用 M1 作 column，descending 为 true。"
                if self.intent == "sort"
                else "新增 output，display 为 table。"
            )
        if self.intent in {"summary", "bar"}:
            if not self.department_field:
                raise AppError(
                    ErrorCode.VALIDATION_FAILED,
                    "当前数据集没有可确认的部门维度，请改在画布中按实际业务维度手动添加分组汇总，或选择包含部门维度的数据集。",
                )
            field_code = TypeAdapter(FieldCode).validate_python(self.department_field)
            instruction += (
                "从 D1 的首个 roots 节点新建独立分支，空图才新增 dataset。不要从已有汇总或图表再汇总。"
                f"新增 aggregate，groups 只放 D1 的已确认部门维度代号 D1.{field_code}（或 {field_code}），"
                "严禁猜测其他维度；protected 为真用 distinct_person，否则用 count，省略 column。"
                "用 add_edge 连接来源与汇总。"
            )
            if self.intent == "bar":
                instruction += (
                    f"再新增 chart，chart_type 为 bar，axis 必须为 D1.{field_code}（或 {field_code}），"
                    'measures 为 ["M1"]，从新增汇总连入。'
                )
        if self.intent in {"field_summary", "field_bar"}:
            if not self.target_group_ref or not self.target_operation:
                raise AppError(
                    ErrorCode.VALIDATION_FAILED,
                    "缺少已确认的业务分组维度与统计方式，禁止猜测首个维度。",
                )
            group_code = TypeAdapter(FieldCode).validate_python(self.target_group_ref)
            measure_clause = "省略 column"
            if self.target_measure_ref is not None:
                measure_code = TypeAdapter(FieldCode).validate_python(self.target_measure_ref)
                measure_clause = f"column 必须为 D1.{measure_code}（或 {measure_code}）"
            instruction += (
                "从 D1 的首个 roots 节点新建独立分支，空图才新增 dataset。不要从已有汇总或图表再汇总。"
                f"新增 aggregate，groups 只放已确认业务维度代号 D1.{group_code}（或 {group_code}），"
                f"operation 为 {self.target_operation}，{measure_clause}，严禁猜测其他维度。"
                "用 add_edge 连接来源与汇总。"
            )
            if self.intent == "field_bar":
                instruction += (
                    f"再新增 chart，chart_type 为 bar，axis 必须为 D1.{group_code}（或 {group_code}），"
                    'measures 为 ["M1"]，从新增汇总连入。'
                )
        if self.intent in {"join", "union", "lookup"}:
            if self.fixed_combine is None or self.fixed_combine.intent != self.intent:
                raise AppError(ErrorCode.VALIDATION_FAILED, "缺少已确认的跨来源组合方案绑定")
            sources_text = "、".join(self.fixed_combine.source_codes)
            if self.intent == "join":
                assert self.fixed_combine.left_key
                assert self.fixed_combine.right_key
                assert self.fixed_combine.how
                instruction += (
                    f"只新增一个 join 节点并连接 {sources_text} 的对应 roots 入口至 left/right 端口，"
                    f"left_key 必须为 {self.fixed_combine.left_key}，right_key 必须为 {self.fixed_combine.right_key}，"
                    f"how 必须为 {self.fixed_combine.how}；禁止猜测其他键列、替换来源或添加多余节点。"
                )
            elif self.intent == "union":
                instruction += (
                    f"只新增一个 union 节点并按顺序将 {sources_text} 的全部 roots 入口连入"
                    " main 端口（ordinal 依次递增）；禁止替换来源或添加任何未确认节点。"
                )
            else:
                assert self.fixed_combine.left_key
                assert self.fixed_combine.right_key
                filter_clause = (
                    "若画布声明了维度参数 P1，可在 D2 入口与 lookup.right 之间至多新增一个"
                    f" filter（column={self.fixed_combine.right_key}, parameter=P1）；"
                    if self.fixed_combine.allow_right_param_filter
                    else "禁止添加额外 filter 节点；"
                )
                instruction += (
                    f"新增 lookup（left_key={self.fixed_combine.left_key},"
                    f" right_key={self.fixed_combine.right_key}）"
                    f"连接 D1 与 D2 入口，{filter_clause}"
                    f"并在 lookup 后新增 aggregate（groups=[{self.fixed_combine.left_key}],"
                    " operation=distinct_person）；禁止猜测其他键列或添加未确认步骤。"
                )
        if self.intent == "nl_proposal":
            if self.nl_hints is None:
                raise AppError(ErrorCode.VALIDATION_FAILED, "缺少已绑定的自然语言分析规划提示")
            instruction += (
                "严格按 nl_plan_hints 中的批准代号（D/N/F/M/P/V）与算子组合提交多步提案。"
                "从 D1 的首个 roots 节点新建独立分支，空图才新增 dataset。"
                "筛选条件仅使用 value_code（V 代号）或 parameter（P 代号），禁止输出任何原始文本或数值常量。"
                "必须按数据流顺序串接全部批准节点，禁止孤立节点、跳过步骤或擅自添加未请求节点。"
                "严禁猜测或替换未出现在 nl_plan_hints 中的业务字段。"
            )
            if self.nl_hints.filter_combine == "union" and len(self.nl_hints.filters) >= 2:
                instruction += (
                    "filter_combine 为 union：从来源节点分别连出各 filter 节点，再以 union 合并后接下游节点。"
                )
            if self.nl_hints.wants_ratio:
                instruction += (
                    "wants_ratio 为 true：aggregate 必须同时声明 second_operation 与 second_column"
                    "（产出 M1 与 M2），并在其后紧接一个 post_calc 节点（numerator=M1, denominator=M2，产出 M3）；"
                    "后续若有排序或图表须引用 M3。"
                )
        return instruction

    def final_instruction(self) -> str:
        return (
            f'本轮工具已成功返回。禁止再调用工具。只输出 JSON 对象 {{"intent":"{self.intent}"}}，'
            "不要附加解释、数字或其他字段。"
        )

    def validate_output(self, output: str) -> str:
        # 只接受完整的单个代号或单字段对象，避免提取子串时忽略编造的数值或额外字段。
        text = unicodedata.normalize("NFKC", output).strip().lower().removesuffix("。").strip()
        if fenced := re.fullmatch(r"```(?:json|text)?\s*([^`]+)```|`([^`]+)`", text):
            text = (fenced[1] or fenced[2]).strip()
        if wrapped := re.fullmatch(r'\{\s*"intent"\s*:\s*"([a-z_]+)"\s*\}|"([a-z_]+)"', text):
            text = wrapped[1] or wrapped[2]
        if self.tool not in self.returned:
            if text == "clarify" and self.intent in PROPOSAL_INTENTS:
                return text
            self.retry_early = True
            raise ModelRetry(self.tool_instruction())
        if text not in {self.intent, self.tool}:
            self.retry_final = True
            raise ModelRetry(self.final_instruction())
        return self.intent

    def assemble(
        self,
        version: str,
        _params: ModelRequestParameters | None = None,
    ) -> tuple[list[ModelMessage], ModelRequestParameters, int]:
        # 不转发 SDK 的历史、思考、工具调用参数、错误、动态描述、元数据或输出 Schema。
        # 仅用静态签名。提案不回放工具参数或本地字段映射。
        proposing = self.intent in PROPOSAL_INTENTS
        name = self.tool
        if self.intent not in QUESTIONS:
            raise AppError(ErrorCode.AI_UNAVAILABLE, "分析意图无效")
        if self.intent in ("sql_fix", "python_fix", "formula_fix"):
            prompt_obj = get_prompt_version(AiScene.ANALYSIS_CHAT, version, field_loc=("route", "prompt_version"))
            if prompt_obj.version not in CODE_FIX_SUPPORTED_PROMPT_VERSIONS:
                msg = f"分析场景路由所选提示词版本（{prompt_obj.version}）不支持节点代码受控报错修复，请升级至 v8。"
                raise AppError(
                    ErrorCode.VALIDATION_FAILED,
                    msg,
                    detail={
                        "reason": "ai_prompt_version_incompatible",
                        "prompt_version": prompt_obj.version,
                        "fields": [
                            {
                                "loc": ["route", "prompt_version"],
                                "code": "ai_prompt_version_incompatible",
                                "message": msg,
                            }
                        ],
                    },
                )
        if self.intent == "nl_proposal":
            prompt_obj = get_prompt_version(AiScene.ANALYSIS_CHAT, version, field_loc=("route", "prompt_version"))
            if prompt_obj.version not in NL_PROPOSAL_SUPPORTED_PROMPT_VERSIONS:
                msg = f"分析场景路由所选提示词版本（{prompt_obj.version}）不支持自然语言条件提案，请升级至 v5。"
                raise AppError(
                    ErrorCode.VALIDATION_FAILED,
                    msg,
                    detail={
                        "reason": "ai_prompt_version_incompatible",
                        "prompt_version": prompt_obj.version,
                        "fields": [
                            {
                                "loc": ["route", "prompt_version"],
                                "code": "ai_prompt_version_incompatible",
                                "message": msg,
                            }
                        ],
                    },
                )
        # 调工具和工具成功后的首次答复各占一步，其余请求共用本轮重试额度。主备共用一次组包。
        normal_steps = 2 if name in self.returned else 1
        if self.attempts >= normal_steps + self.retry_limit:
            raise AppError(ErrorCode.AI_UNAVAILABLE, "分析问答已达到本轮重试上限")
        fragments: list[dict[str, object]] = [{"source": "intent", "intent": self.intent}]
        tools: list[ToolDefinition] = []
        if draft_kind(self.intent):
            if self.node_input is None or self.node_input.kind != draft_kind(self.intent):
                raise AppError(ErrorCode.PERMISSION_DENIED, "未授权起草该节点")
            dumped_input = AssistantInput.model_validate_json(self.node_input.model_dump_json()).model_dump(
                mode="json",
                exclude_none=True,
                exclude_defaults=True,
            )
            # 保留必选固定键 source / kind / port / columns / protected，避免破坏既有契约测试。
            dumped_input["source"] = "node_input"
            dumped_input["kind"] = self.node_input.kind
            dumped_input["port"] = self.node_input.port
            dumped_input["columns"] = dict(self.node_input.columns)
            dumped_input["protected"] = self.node_input.protected
            fragments.append(dumped_input)
        elif proposing:
            fragments.append(Catalog.model_validate_json(self.catalog.model_dump_json()).model_dump(mode="json"))
            if self.intent == "nl_proposal":
                if self.nl_hints is None:
                    raise AppError(ErrorCode.VALIDATION_FAILED, "缺少自然语言受控规划提示")
                fragments.append(
                    NlPlanHints.model_validate_json(self.nl_hints.model_dump_json()).model_dump(mode="json")
                )
            if self.anchor is not None:
                if self.anchor_port not in ("output", "matched", "unmatched"):
                    raise AppError(ErrorCode.VALIDATION_FAILED, "请选择有效输出端口")
                fragments.append(
                    {
                        "source": "anchor",
                        "node": TypeAdapter(NodeCode).validate_python(self.anchor),
                        "port": self.anchor_port,
                    }
                )
        if name in self.returned:
            result: Proposed | Fragment | None
            if proposing:
                result = Proposed()
            elif name == READ_FACTS and self.intent in ("sample_inspect", "detail_inspect"):
                result = self.row_slice
            elif name == READ_FACTS:
                result = self.facts
            else:
                result = self.catalog
            if result is None or (isinstance(result, Facts) and result.suppressed and result.items):
                raise AppError(ErrorCode.AI_UNAVAILABLE, "缺少可用的分析数据依据")
            dumped_fragment = (
                type(result)
                .model_validate_json(result.model_dump_json())
                .model_dump(mode="json", exclude_none=isinstance(result, Facts))
            )
            if isinstance(result, RowSliceEvidence) and result.total_rows is None:
                dumped_fragment.pop("total_rows", None)
            fragments.append(dumped_fragment)
            if self.retry_final:
                fragments.append({"source": "issue_code", "code": "invalid_answer"})
        else:
            tools.append(
                ToolDefinition(
                    name=name,
                    description=DESCRIPTIONS[name],
                    parameters_json_schema=(
                        DraftCode if draft_kind(self.intent) else ProposalBatch if proposing else NoArguments
                    ).model_json_schema(),
                )
            )
            if self.attempts:
                fragments.append(
                    {
                        "source": "issue_code",
                        "code": "invalid_operations" if proposing else "empty_arguments_required",
                    }
                )
        # 工具与最终回复分步发出。只补充当前协议，不回放 ModelRetry 原文或任何上游内容。
        instructions = (
            get_prompt_version(AiScene.ANALYSIS_CHAT, version).instructions
            + "\n"
            + (self.final_instruction() if name in self.returned else self.tool_instruction())
        )
        body = json.dumps(fragments, ensure_ascii=False, separators=(",", ":"))
        if len(body) > 24000:
            raise AppError(ErrorCode.AI_UNAVAILABLE, "分析结构过长，请缩小范围")
        self.attempts += 1
        messages: list[ModelMessage] = [ModelRequest(parts=[SystemPromptPart(instructions), UserPromptPart(body)])]
        schema_chars = sum(
            len(t.name) + len(t.description or "") + len(json.dumps(t.parameters_json_schema)) for t in tools
        )
        self.audit = {
            "request_no": self.attempts,
            "payload_bytes": len((instructions + body).encode())
            + sum(len((t.name + (t.description or "") + json.dumps(t.parameters_json_schema)).encode()) for t in tools),
            "catalog_count": int(proposing or DESCRIBE in self.returned),
            "fact_count": (
                len(self.facts.items)
                if self.facts and READ_FACTS in self.returned
                else (self.row_slice.returned_rows if self.row_slice and READ_FACTS in self.returned else 0)
            ),
            "group_count": (
                len({f.group for f in self.facts.items})
                if self.facts and not self.facts.suppressed and READ_FACTS in self.returned
                else 0
            ),
            "sample_row_count": (self.row_slice.returned_rows if self.row_slice and READ_FACTS in self.returned else 0),
            "issue_count": int(fragments[-1].get("source") == "issue_code"),
        }
        return messages, ModelRequestParameters(function_tools=tools), schema_chars

    def answer(
        self,
        output: object,
        *,
        comparison: Comparison | None = None,
        aliases: tuple[str, ...] = (),
        groups: tuple[str, ...] | None = (),
    ) -> str:
        if (
            self.intent in PROPOSAL_INTENTS
            and self.batch
            and self.proposal_tool in self.returned
            and output == self.intent
        ):
            return "提案已通过结构校验，请查看差异。"
        if output == "clarify":
            return _GUIDANCE
        expected_tool = self.tool
        if self.intent in PROPOSAL_INTENTS or output != self.intent or expected_tool not in self.returned:
            raise AppError(ErrorCode.AI_UNAVAILABLE, "未取得可验证的分析回答")
        if self.intent in ("sample_inspect", "detail_inspect"):
            if self.row_slice is None:
                raise AppError(ErrorCode.AI_UNAVAILABLE, "缺少可用的样本或明细分片依据")
            rs = self.row_slice
            mode_title = "有界抽样诊断" if rs.scope_kind == "sample" else "有界明细分片核对"
            col_names = [self.row_slice_column_labels.get(c, c) for c in rs.columns]
            null_counts: list[str] = []
            for code in rs.columns:
                null_n = sum(1 for row in rs.rows if row.get(code) is None or row.get(code) == "")
                if null_n > 0:
                    null_counts.append(f"{self.row_slice_column_labels.get(code, code)} 空值 {null_n} 条")
            quality_line = (
                "样本内缺失/空值提示：" + "、".join(null_counts[:6]) + "。"
                if null_counts
                else "当前脱敏样本分片内未检出空值单元格。"
            )
            count_text = (
                f"{rs.returned_rows} / 共 {rs.total_rows} 行"
                if rs.total_rows is not None
                else f"{rs.returned_rows} 行（未附带全量汇总统计）"
            )
            return (
                f"节点 {rs.node} · {mode_title}"
                f"（已脱敏核查 {count_text}，可见列 {len(col_names)} 项）\n"
                f"核查列：{'、'.join(col_names) if col_names else '无'}。\n"
                f"{quality_line}\n"
                f"样本局限：{rs.sample_limitation}"
            )
        if self.intent == "facts":
            if not self.facts:
                raise AppError(ErrorCode.AI_UNAVAILABLE, "缺少汇总依据")
            facts = self.facts
            if facts.suppressed:
                return (
                    f"节点 {facts.node} 的汇总受小样本保护，无法展示或推算。"
                    "不展示个人数值，也未按问题中的姓名或部门筛选。"
                )
            scope = f"节点 {facts.node} · 本次汇总（全部可见分组）"
            if comparison and comparison.group is not None:
                scope = f"节点 {facts.node} · 仅核对本次可见分组，不展示个人数值。"
            if groups is None:
                if comparison and (comparison.group is not None or comparison.share or comparison.anomaly):
                    return f"{scope}\n凭据未保留完整分组名称，无法核对。请查看本次节点结果。"
                scope += "\n分组名称过长，已按原始序号显示，请对照本次节点结果。"
                # 空值不签发事实，按最大原始组号留出空位，不能按有效值数量重新编号。
                groups = ("",) * max((item.group for item in facts.items), default=0)
            if comparison:
                result = comparison.render(facts, aliases, groups)
                return f"{scope}\n{result}"
            labels = {"distinct_person": "去重人数", "count": "计数", "avg": "平均值", "sum": "合计"}
            lines = [
                f"第 {f.group} 组，指标 {f.metric} 的{labels[f.operation]}为 {format_value(f.value)}。"
                for f in facts.items
            ]
            return f"{scope}\n" + ("\n".join(lines) or "没有可展示的数值。")
        if explain_kind(self.intent) is not None:
            if not self.code_explanation:
                raise AppError(ErrorCode.VALIDATION_FAILED, "请先选中一个 SQL、Python 或公式节点再请求解释当前代码")
            return self.code_explanation
        if self.intent == "fields":
            return (
                "\n".join(
                    d.code
                    + " 的字段为 "
                    + "、".join(k + ("（维度）" if v == "dimension" else "（度量）") for k, v in d.columns.items())
                    for d in self.catalog.datasets
                )
                or "暂无可用数据集。"
            )
        labels = {
            "dataset": "读取数据集",
            "excel": "Excel 输入",
            "trim": "去除空白",
            "convert_type": "类型转换",
            "missing_values": "处理缺失值",
            "validate_unique": "唯一性校验",
            "deduplicate": "去重",
            "clean": "高级清洗",
            "drop_empty": "一键清理空行列",
            "split_merge_columns": "多列拆分与合并",
            "standardize": "业务标准化",
            "window_stats": "窗口与统计分析",
            "cohort_retention": "留存队列分析",
            "hypothesis_test": "假设检验",
            "anova_test": "单因素方差分析（ANOVA）",
            "weighted_stats": "抽样加权统计",
            "crosstab_analysis": "问卷交叉分析",
            "ml_cluster": "聚类分析",
            "ml_supervised": "回归与分类",
            "anomaly_detect": "异常检测",
            "ts_forecast": "时间序列预测",
            "association_rules": "关联规则",
            "subflow": "子流程",
            "filter": "筛选",
            "split": "条件分流",
            "join": "关联",
            "union": "追加合并",
            "lookup": "查维",
            "org_match": "经办与部门匹配",
            "aggregate": "分组汇总",
            "post_calc": "计算比值",
            "select_rename": "选列改名",
            "sort": "排序",
            "output": "输出",
            "chart": "图表展示",
            "formula": "公式",
            "sql": "SQL",
            "python": "Python",
        }
        if self.intent == "nodes":
            return "支持的节点类型有" + "、".join(labels[t] for t in self.catalog.types) + "。"
        nodes = "、".join(f"{k}（{labels[t]}）" for k, t in self.catalog.nodes.items())
        edges = "、".join(f"{a} → {b}" for a, b in self.catalog.edges)
        return (nodes or "请先保存或打开画布。") + (f"\n连接关系为 {edges}。" if edges else "")
