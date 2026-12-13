"""分析问答的封闭词表。每次发给供应商的内容都从本轮可信投影重新构造。"""

import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, TypeAdapter
from pydantic_ai.messages import ModelMessage, ModelRequest, SystemPromptPart, UserPromptPart
from pydantic_ai.models import ModelRequestParameters
from pydantic_ai.tools import ToolDefinition

from app.ai.prompts import get_prompt_version
from app.ai.proposal import DraftCode, ProposalBatch, Proposed
from app.core.errors import AppError, ErrorCode
from app.db.ai_enums import AiScene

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
    "filter",
    "split",
    "join",
    "union",
    "lookup",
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
    "bar": r"按部门(?:分组)?(?:统计|汇总)(?:人数|数量|记录数)(?:并|，)?(?:画|绘制|生成)(?:一张)?柱状图",
    "line": r"(?:把选中图表)?改为折线图",
    "branch": r"从选中节点分支添加输出",
    "remove": r"删除选中节点",
    "sort": r"按汇总值降序排列",
    "output": r"添加输出节点",
    "join": r"关联已选数据集",
    "union": r"追加合并已选数据集",
    "lookup": r"查维后按部门统计人数",
    "graph": r"(?:当前|这个)?画布(?:的)?(?:结构|流程|节点关系|有什么|做了什么|是怎么连接的)?",
    "fields": (
        r"(?:当前|这个)?(?:数据集)?(?:有|包含)?(?:哪些|什么)?(?:可用|可用的|授权的)?"
        r"(?:数据集|字段|列|维度|度量)(?:有哪些|有什么)?"
    ),
    "nodes": r"(?:支持|可以使用|有)?(?:哪些|什么)?节点(?:类型)?(?:有哪些|有什么)?",
    "facts": (
        r"(?:本次|当前|这个)?(?:节点)?(?:运行|执行|分析|汇总|统计)?"
        r"(?:结果|数据|人数|去重人数|计数)(?:是多少|是什么|如何|有多少|怎么样)?"
    ),
}


def parse_intent(question: str) -> Intent:
    # 不截取关键字。任何无法解释的前后缀（包括筛选条件）都留在本地。
    text = re.sub(r"\s+", "", question).rstrip("？?。！!")
    for intent, pattern in _PATTERNS.items():
        if re.fullmatch(
            r"(?:请|请问|帮我|请帮我)?(?:说明|解释|解读|查看|介绍|看看|分析|列出|描述|总结)?(?:一下)?" + pattern, text
        ):
            return intent
    raise AppError(
        ErrorCode.VALIDATION_FAILED, "请只询问画布结构、可用字段、节点类型或本次汇总结果，去掉名称、代码和筛选条件"
    )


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
    anchor: NodeCode | None = None
    anchor_port: Literal["output", "matched", "unmatched"] | None = None
    batch: ProposalBatch | DraftCode | None = None
    node_input: AssistantInput | None = None
    input_names: tuple[str, ...] = ()

    @property
    def proposal_tool(self) -> str:
        return DRAFT_TOOLS.get(draft_kind(self.intent) or "", PROPOSE)

    returned: set[str] = field(default_factory=set)
    attempts: int = 0
    audit: dict[str, int] = field(default_factory=dict)

    def assemble(self, version: str) -> tuple[list[ModelMessage], ModelRequestParameters, int]:
        # 不转发 SDK 的历史、思考、工具调用参数、错误、动态描述、元数据或输出 Schema。
        # 仅用静态签名。提案不回放工具参数或本地字段映射。
        proposing = self.intent in PROPOSAL_INTENTS
        name = self.proposal_tool if proposing else READ_FACTS if self.intent == "facts" else DESCRIBE
        if self.intent not in QUESTIONS:
            raise AppError(ErrorCode.AI_UNAVAILABLE, "分析意图无效")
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
                        "code": "invalid_operations" if proposing else "工具参数无效，请使用空参数重试",
                    }
                )
        instructions = get_prompt_version(AiScene.ANALYSIS_CHAT, version).instructions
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

    def answer(self, output: object) -> str:
        if (
            self.intent in PROPOSAL_INTENTS
            and self.batch
            and self.proposal_tool in self.returned
            and output == self.intent
        ):
            return "提案已通过结构校验，请查看差异。"
        if output == "clarify":
            return "请说明你想了解画布结构、可用字段、节点类型还是本次汇总结果。"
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
                return f"节点 {facts.node} 的汇总受小样本保护，无法展示或推算。"
            labels = {"distinct_person": "去重人数", "count": "计数", "avg": "平均值", "sum": "合计"}
            lines = [f"第 {f.group} 组，指标 {f.metric} 的{labels[f.operation]}为 {f.value}。" for f in facts.items]
            return f"节点 {facts.node} 的本次汇总\n" + ("\n".join(lines) or "没有可展示的数值。")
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
            "filter": "筛选",
            "split": "条件分流",
            "join": "关联",
            "union": "追加合并",
            "lookup": "查维",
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
