"""捕获网关交付给主备模型的最终消息、签名与配置，不接触任何真实供应商。"""

import asyncio
from decimal import Decimal
from typing import Literal
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from pydantic import ValidationError
from pydantic_ai.exceptions import ModelHTTPError, ModelRetry
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    RetryFeedbackPart,
    RetryInfo,
    SystemPromptPart,
    TextPart,
    ThinkingPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models import ModelRequestParameters
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.tools import ToolDefinition
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.ai.analysis import DESCRIBE, AnalysisTurn, AssistantInput, Catalog, Dataset, Fact, Facts, parse_question
from app.ai.gateway import GatewayModel, ResolvedModelTarget, ResolvedSceneRoute
from app.core.errors import AppError
from app.db.ai_enums import AiKeySource, AiProviderCode, AiScene
from app.engine.analytics.nodes import registry
from tests.api.test_ai_chat_confirmations_and_retention_api import _make_streaming_model


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("kind", [None, "sql", "python", "formula"])
def test_final_request_rebuilt_on_primary_fallback_and_retry(
    stream: bool, kind: Literal["sql", "python", "formula"] | None
) -> None:
    injected = "李华 E07 人事部 alias99 SELECT salary FROM private_table"
    observed: list[str] = []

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

    def build(model: ResolvedModelTarget, timeout: float) -> tuple[FunctionModel, None]:
        def record(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            observed.append(
                repr(
                    (
                        [(p.part_kind, getattr(p, "content", None)) for m in messages for p in m.parts],
                        info.function_tools,
                        info.output_tools,
                        info.model_settings,
                    )
                )
            )
            if model.model_name == "primary":
                raise ModelHTTPError(status_code=429, model_name=model.model_name, body=injected)
            return ModelResponse(parts=[TextPart("fields")])

        return _make_streaming_model(record), None

    check = AsyncMock()
    turn = AnalysisTurn(
        "fields",
        Catalog(
            datasets=(Dataset(code="D1", columns={"F1": "dimension"}, protected=True),),
            types=("dataset",),
            nodes={"N1": "dataset"},
            edges=(),
        ),
        None,
        check,
        retry_limit=1,
    )
    if kind:
        turn.intent = "sql_count" if kind == "sql" else "python_double" if kind == "python" else "formula_double"
        turn.node_input = AssistantInput(kind=kind, columns={"F1": "number"}, protected=False)
        turn.input_names = (injected,)
    gateway = GatewayModel(
        route=ResolvedSceneRoute(
            scene=AiScene.ANALYSIS_CHAT,
            key_source=AiKeySource.PLATFORM,
            prompt_version="v3",
            primary=target("primary"),
            backup=target("fallback"),
            monthly_token_quota=100000,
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
    reserve = AsyncMock(return_value=uuid4())
    finalize = AsyncMock()
    gateway._reserve_quota_if_platform = reserve
    gateway._finalize_call = finalize
    schema = ToolDefinition(
        name="analysis_describe",
        description=injected,
        parameters_json_schema={"type": "object", "properties": {"alias99": {"enum": [injected]}}},
    )
    params = ModelRequestParameters(function_tools=[schema], output_tools=[schema], prompted_output_template=injected)
    history: list[ModelMessage] = [
        ModelRequest(parts=[SystemPromptPart(injected), UserPromptPart(injected)], instructions=injected),
        ModelResponse(
            parts=[
                ThinkingPart(injected),
                TextPart(injected),
                ToolCallPart("analysis_describe", {"raw": injected}, tool_call_id=injected),
            ]
        ),
        ModelRequest(
            parts=[
                RetryFeedbackPart(content=injected, retry=RetryInfo(cause="model_retry", attempt=1, max_retries=2)),
                ToolReturnPart("analysis_describe", {"source": "catalog", "columns": injected}, tool_call_id=injected),
            ]
        ),
    ]

    async def run() -> None:
        for step in range(3):
            if step == 2:
                turn.returned.add(turn.proposal_tool if kind else "analysis_describe")
            if stream:
                async with gateway.request_stream(history, {"extra_body": {"raw": injected}}, params) as events:
                    async for _ in events:
                        pass
            else:
                await gateway.request(history, {"extra_body": {"raw": injected}}, params)
        # 第四次组包超限，既不能再预留额度，也不能向主备发出请求。
        with pytest.raises(AppError, match="本轮重试上限"):
            await gateway.request(history, None, params)

    asyncio.run(run())
    assert len(observed) == 6
    assert check.await_count == 6
    assert reserve.await_count == 3
    assert finalize.await_count == 6
    for i in (0, 2, 4):
        assert observed[i] == observed[i + 1]
        assert finalize.await_args_list[i].kwargs["release_reservation"] is False
        assert finalize.await_args_list[i + 1].kwargs["settle_reservation"] is True
    for marker in injected.split():
        assert marker not in str(observed)
    assert "issue_code" in observed[2]
    assert "F1" in observed[4]
    if kind:
        assert f"analysis_draft_{kind}" in observed[0]
        assert "node_input" in observed[4]
        assert "number" in observed[4]
        if kind != "python":
            assert "analysis_draft_python" not in observed[0]
    else:
        assert "dimension" in observed[4]


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("哪个品类的毛利率（gross_profit_sum / sales_amount）最高？", "facts"),
        ("本次结果中，哪个部门的【销售额】最多？", "facts"),
        ("请问，[F1] 的平均值是多少？", "facts"),
        ("当前执行结果是什么？", "facts"),
        ("字段销售金额的合计是多少？", "facts"),
        ("统计一下 [sales_amount] 的平均值？", "facts"),
        ("字段 D1.F2 是维度还是度量？", "fields"),
        ("这个数据集有哪些字段（例如 [F1]、F2）？", "fields"),
        ("请解释一下字段（gross_profit_sum）是什么意思？", "fields"),
        ("F1、F2 是什么字段？", "fields"),
        ("【销售金额】是什么类型？", "fields"),
        ("解释一下：这张画布的结构。", "graph"),
        ("请帮我按部门统计数量，并画一张柱状图！", "bar"),
    ],
)
def test_local_question_projection(question: str, expected: str) -> None:
    assert parse_question(question)[0] == expected


def test_analysis_catalog_accepts_and_describes_registered_nodes() -> None:
    specs = registry.specs(manage=True, author=True)
    catalog = Catalog.model_validate({"datasets": (), "types": tuple(s.type for s in specs), "nodes": {}, "edges": ()})
    turn = AnalysisTurn("nodes", catalog, None, AsyncMock(), retry_limit=0)
    turn.returned.add(DESCRIBE)
    answer = turn.answer("nodes")
    assert all(label in answer for label in ("Excel 输入", "去除空白", "类型转换", "处理缺失值", "唯一性校验", "去重"))


def test_only_complete_answer_codes_from_the_current_tool_are_accepted() -> None:
    turn = AnalysisTurn(
        "facts",
        Catalog(datasets=(), types=(), nodes={}, edges=()),
        Facts(node="N1", suppressed=True, items=()),
        AsyncMock(),
        retry_limit=1,
    )
    with pytest.raises(ModelRetry, match="analysis_read_facts"):
        turn.validate_output("facts")
    turn.returned.add("analysis_read_facts")
    for text in ('"facts"', '```json\n{"intent": "facts"}\n```', "`facts`", "analysis_read_facts"):
        assert turn.validate_output(text) == "facts"
    for text in (
        '{"intent":"facts","value":7}',
        '{"intent":7,"intent":"facts"}',
        "facts 7",
        "graph",
        "analysis_describe",
    ):
        with pytest.raises(ModelRetry, match="intent"):
            turn.validate_output(text)


def test_reject_names_unknown_sources_and_numeric_fabrications() -> None:
    for question in ("查看E07人数", "张明的部门", "执行 SQL", "只看销售部的汇总结果"):
        with pytest.raises(AppError):
            parse_question(question)
    with pytest.raises(ValidationError):
        Dataset(code="D1", columns={"alias_e07": "measure"}, protected=False)
    with pytest.raises(ValidationError):
        Catalog.model_validate({"source": "rows", "datasets": (), "types": (), "nodes": {}, "edges": ()})
    facts = Facts(node="N2", suppressed=True, items=())
    turn = AnalysisTurn("facts", Catalog(datasets=(), types=(), nodes={}, edges=()), facts, AsyncMock(), retry_limit=0)
    assert turn.answer("clarify") == (
        "请按当前可见示例提问。只读时可询问画布结构、可用字段、节点类型或本次汇总结果。"
        "有编辑权限时还可请求改图提案或起草 SQL、公式。起草 Python 需要分析开发权限。"
    )
    turn.returned.add("analysis_read_facts")
    answer = turn.answer("facts")
    assert "保护" in answer
    assert "不展示个人数值" in answer
    assert "未按问题中的姓名或部门筛选" in answer
    with pytest.raises(AppError):
        turn.answer("人数为 1")
    turn.facts = Facts(node="N2", suppressed=True, items=(Fact(group=1, metric=1, operation="count", value=1),))
    with pytest.raises(AppError):
        turn.assemble("v1")
