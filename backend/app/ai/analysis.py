"""分析问答的封闭词表。每次发给供应商的内容都从本轮可信投影重新构造。"""

import json
import re
import unicodedata
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Annotated, Literal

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
    "summary",
    "bar",
    "line",
    "branch",
    "remove",
    "sort",
    "output",
    "join",
    "union",
    "lookup",
]
type NodeKind = Literal[
    "dataset",
    "excel",
    "trim",
    "convert_type",
    "missing_values",
    "validate_unique",
    "deduplicate",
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


class Facts(Fragment):
    source: Literal["protected_stats"] = "protected_stats"
    node: NodeCode
    suppressed: bool
    items: tuple[Fact, ...] = Field(max_length=50)


QUESTIONS: dict[Intent, str] = {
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
    "line": "改为折线图",
    "branch": "从选中节点分支添加输出",
    "remove": "删除选中节点",
    "sort": "按汇总值降序排列",
    "output": "添加输出节点",
    "join": "关联已选数据集",
    "union": "追加合并已选数据集",
    "lookup": "查维后按部门统计人数",
    "graph": "解释当前画布结构",
    "fields": "有哪些可用字段",
    "nodes": "支持哪些节点类型",
    "facts": "解读本次汇总结果",
}
# 名称、代号和括号里的算式只参与本地分类，绝不把匹配内容拼到模型请求中。
_FIELD = r"(?:[a-zA-Z_][a-zA-Z0-9_.]{0,63}|[\u4e00-\u9fff]{1,24})"
_REFERENCE = rf"(?:{_FIELD}|[\[【「`\"(]{_FIELD}[\]】」`\")])"
_ANNOTATION = rf"(?:\({_REFERENCE}(?:[-+*/]{_REFERENCE})?\))?"
_FIELD_LIST = rf"{_REFERENCE}(?:[,、]{_REFERENCE})*(?:[和与]{_REFERENCE})?"
_PATTERNS: dict[Intent, str] = {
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
    # 先识别数值问题，避免将「汇总结果是什么」中的「汇总结果」误识别为字段名。
    "facts": (
        r"(?:本次|当前|这个)?(?:节点)?(?:运行|执行|分析|汇总|统计)?"
        r"(?:结果|数据|人数|去重人数|计数)(?:是多少|是什么|如何|有多少|怎么样)?"
        rf"|(?:本次|当前)?(?:汇总|统计)?(?:结果中,?)?(?:哪个|哪一)(?:组|个组|类|品类|部门)的?"
        rf"{_REFERENCE}{_ANNOTATION}(?:最高|最低|最大|最小|最多|最少)"
        rf"|(?:统计|计算|求)?(?:一下)?(?:字段|指标)?{_REFERENCE}{_ANNOTATION}的?"
        r"(?:合计|平均值|总和|汇总结果|统计结果)(?:是多少|如何|怎么样)?"
        rf"|(?:字段|指标)?{_REFERENCE}{_ANNOTATION}(?:是多少|有多少)"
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


def parse_question(question: str) -> tuple[Intent, Comparison | None]:
    text = re.sub(r"\s+", "", unicodedata.normalize("NFKC", question)).rstrip("?。!.！")
    text = re.sub(r"^(?:请问|请帮我|帮我|请|能否|能不能|可以帮我),?", "", text)
    text = re.sub(r"^(?:说明|解释|解读|查看|介绍|看看|分析|列出|描述|总结|看)(?:一下)?[:,]?", "", text)
    # 保留整句匹配，不能把筛选条件当成中文列名。
    if re.search(r"只看|仅看|筛选|过滤|限定|只要|排除|等于|大于|小于|忽略", text):
        raise AppError(ErrorCode.VALIDATION_FAILED, "分析对话不支持筛选条件或执行指令")
    if re.fullmatch(r"(?:本次|当前|这个)?(?:节点|分组汇总|汇总)的结果(?:是什么|如何|怎么样)?", text):
        return "facts", None
    for intent, pattern in _PATTERNS.items():
        if intent == "facts" and (comparison := parse_comparison(text, question)):
            return "facts", comparison
        if re.fullmatch(pattern, text):
            return intent, None
    raise AppError(ErrorCode.VALIDATION_FAILED, _GUIDANCE + "请去掉代码和筛选条件。")


DESCRIBE = "analysis_describe"
READ_FACTS = "analysis_read_facts"
PROPOSE = "analysis_propose"
DRAFT_SQL = "analysis_draft_sql"
DRAFT_PYTHON = "analysis_draft_python"
DRAFT_FORMULA = "analysis_draft_formula"
DRAFT_TOOLS = {"sql": DRAFT_SQL, "python": DRAFT_PYTHON, "formula": DRAFT_FORMULA}


def draft_kind(intent: Intent) -> Literal["python", "sql", "formula"] | None:
    if intent.startswith("python_"):
        return "python"
    if intent.startswith("sql_"):
        return "sql"
    return "formula" if intent.startswith("formula_") else None


PROPOSAL_INTENTS = frozenset(QUESTIONS) - {"graph", "fields", "nodes", "facts"}
DESCRIPTIONS = {
    PROPOSE: (
        "只提交一批改动提案，节点用 N 代号，边用 E 代号，D1 为所选数据集。"
        "多源用 roots 找入口，列用 D1.F1、D2.F1 等代号，M1 为汇总度量，不保存或执行。"
    ),
    DRAFT_SQL: "起草只读聚合 SQL。仅从 dataset 读取，按维度分组，禁止别名、筛选及子查询。",
    DRAFT_PYTHON: (
        "起草受限 Python，单个 compute(df) 函数，仅有一条 return。引用度量用 pl.col('F1')，"
        "非涉人返回 df.with_columns((pl.col('F1') * 2).alias('result'))，涉人返回汇总字典。"
    ),
    DRAFT_FORMULA: "起草单列公式，使用 F 代号、四则运算、比较、if、coalesce、length 或 year。",
    DESCRIBE: "读取授权数据集、字段代号、节点类型与连接关系",
    READ_FACTS: "读取已运行节点的受保护汇总",
}


@dataclass(slots=True)
class AnalysisTurn:
    intent: Intent
    catalog: Catalog
    facts: Facts | None
    check: Callable[[], Awaitable[None]]
    retry_limit: int
    anchor: NodeCode | None = None
    anchor_port: Literal["output", "matched", "unmatched"] | None = None
    department_field: str | None = None
    batch: ProposalBatch | DraftCode | None = None
    node_input: AssistantInput | None = None
    input_names: tuple[str, ...] = ()
    retry_early: bool = False
    retry_final: bool = False
    returned: set[str] = field(default_factory=set)
    attempts: int = 0
    audit: dict[str, int] = field(default_factory=dict)

    @property
    def proposal_tool(self) -> str:
        return DRAFT_TOOLS.get(draft_kind(self.intent) or "", PROPOSE)

    @property
    def tool(self) -> str:
        if self.intent in PROPOSAL_INTENTS:
            return self.proposal_tool
        return READ_FACTS if self.intent == "facts" else DESCRIBE

    def tool_instruction(self) -> str:
        instruction = f"本步只调用 {self.tool} 一次，不输出文本。"
        if self.tool in (DESCRIBE, READ_FACTS):
            return instruction + "参数必须是空对象 {}，不要传节点、字段或意图。"
        if self.tool != PROPOSE:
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

    def assemble(self, version: str) -> tuple[list[ModelMessage], ModelRequestParameters, int]:
        # 不转发 SDK 的历史、思考、工具调用参数、错误、动态描述、元数据或输出 Schema。
        # 仅用静态签名。提案不回放工具参数或本地字段映射。
        proposing = self.intent in PROPOSAL_INTENTS
        name = self.tool
        if self.intent not in QUESTIONS:
            raise AppError(ErrorCode.AI_UNAVAILABLE, "分析意图无效")
        # 调工具和工具成功后的首次答复各占一步，其余请求共用本轮重试额度。主备共用一次组包。
        normal_steps = 2 if name in self.returned else 1
        if self.attempts >= normal_steps + self.retry_limit:
            raise AppError(ErrorCode.AI_UNAVAILABLE, "分析问答已达到本轮重试上限")
        fragments: list[dict[str, object]] = [{"source": "intent", "intent": self.intent}]
        tools: list[ToolDefinition] = []
        if draft_kind(self.intent):
            if self.node_input is None or self.node_input.kind != draft_kind(self.intent):
                raise AppError(ErrorCode.PERMISSION_DENIED, "未授权起草该节点")
            fragments.append(
                AssistantInput.model_validate_json(self.node_input.model_dump_json()).model_dump(mode="json")
            )
        elif proposing:
            fragments.append(Catalog.model_validate_json(self.catalog.model_dump_json()).model_dump(mode="json"))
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
            result = Proposed() if proposing else self.facts if name == READ_FACTS else self.catalog
            if result is None or (isinstance(result, Facts) and result.suppressed and result.items):
                raise AppError(ErrorCode.AI_UNAVAILABLE, "缺少可用的汇总依据")
            fragments.append(type(result).model_validate_json(result.model_dump_json()).model_dump(mode="json"))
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
            "fact_count": len(self.facts.items) if self.facts and READ_FACTS in self.returned else 0,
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
        if (
            self.intent in PROPOSAL_INTENTS
            or output != self.intent
            or (READ_FACTS if self.intent == "facts" else DESCRIBE) not in self.returned
        ):
            raise AppError(ErrorCode.AI_UNAVAILABLE, "未取得可验证的分析回答")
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
