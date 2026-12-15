"""分析对话的输入快照、复核和受控回复。只供对话服务调用，不注册为 AI 工具。"""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, TextPart, UserPromptPart
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.agent import AiRunDeps
from app.ai.analysis import PROPOSAL_INTENTS, QUESTIONS, AnalysisTurn, parse_question
from app.ai.comparison import Comparison
from app.ai.protocol import AnalysisAnswer
from app.ai.tools.registry import verify_live_ai_session_state
from app.auth.authorization import has_permission_anywhere, refresh_tenant_grants
from app.auth.permissions import ANALYSIS_CANVAS_EXECUTE
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import SecretBox
from app.core.settings import Settings
from app.db.tenant.ai import AnalysisProposal
from app.modules.ai.schemas import AnalysisChatRequest
from app.modules.analysis import service as analysis_service
from app.modules.analysis.schemas import ProposalBase
from app.tenancy import open_tenant_session


@dataclass(frozen=True, slots=True)
class AnalysisChat:
    """分析标签只供本地渲染，既不进入模型上下文，也不进入历史汇总。"""

    turn: AnalysisTurn
    base: ProposalBase | None
    comparison: Comparison | None
    aliases: tuple[str, ...]
    groups: tuple[str, ...] | None

    @property
    def question(self) -> str:
        return QUESTIONS[self.turn.intent]

    async def reply(self, run_id: UUID, output: object) -> tuple[AnalysisAnswer, list[ModelMessage]]:
        await self.turn.check()
        facts = self.turn.facts
        answer = AnalysisAnswer(
            run_id=run_id,
            text=self.turn.answer(output, comparison=self.comparison, aliases=self.aliases, groups=self.groups),
            node_code=facts.node if facts else None,
            suppressed=bool(facts and facts.suppressed),
        )
        # 分析历史只保存受控意图与结构答复，不留存原问题、工具载荷、模型文本或旧数值。
        safe_reply = "历史汇总不保留数值，请重新运行节点查看。" if facts else answer.text
        return answer, [
            ModelRequest(parts=[UserPromptPart(self.question)]),
            ModelResponse(parts=[TextPart(safe_reply)]),
        ]


async def prepare_analysis_chat(
    platform: AsyncSession,
    tenant: AsyncSession,
    *,
    deps: AiRunDeps,
    request: AnalysisChatRequest,
    canvas_id: UUID | None,
    now: datetime,
    secret_box: SecretBox,
    settings: Settings,
    retry_limit: int,
) -> AnalysisChat:
    """流前取得本轮依据，后续复核重新开短会话，不跨模型调用持有数据库连接。"""
    ctx = deps.tenant_context
    fresh = await refresh_tenant_grants(ctx, tenant, platform_session=platform, now=now)
    intent, comparison = parse_question(request.question)
    token = request.evidence if intent == "facts" else None
    base = None
    anchor = None
    vocabulary = None
    receipt = None
    if intent in PROPOSAL_INTENTS:
        base = request.proposal
        if not base:
            raise AppError(ErrorCode.VALIDATION_FAILED, "请先选择提案数据集")
        if await tenant.scalar(
            select(AnalysisProposal.id).where(
                AnalysisProposal.conversation_id == deps.conversation_id, AnalysisProposal.turn_id == base.turn_id
            )
        ):
            raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "本轮已生成提案，请查看原提案")
        try:
            catalog, anchor, vocabulary = await analysis_service.proposal_input(fresh, tenant, canvas_id, base)
        except KeyError, ValueError:
            raise AppError(ErrorCode.VALIDATION_FAILED, "请检查当前草稿") from None
        if intent in {"summary", "bar"} and not vocabulary.department_ref:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "当前数据集没有可确认的部门维度，请改在画布中按实际业务维度手动添加分组汇总，或选择包含部门维度的数据集。",
            )
    else:
        catalog, receipt = await analysis_service.analysis_snapshot(
            fresh, tenant, canvas_id, token=token, box=secret_box, clock=deps.clock
        )
        if intent == "facts":
            if not has_permission_anywhere(fresh, ANALYSIS_CANVAS_EXECUTE):
                raise AppError(ErrorCode.PERMISSION_DENIED, "读取汇总需要画布执行权限")
            if receipt is None:
                raise AppError(ErrorCode.VALIDATION_FAILED, "请先运行并选中汇总节点")

    policy_version = fresh.grants.policy_version

    async def recheck() -> None:
        await verify_live_ai_session_state(deps)
        async with (
            deps.platform_session_factory() as ps,
            open_tenant_session(
                ctx.tenant_id, platform_session=ps, engine_pool=deps.engine_pool, now=deps.clock()
            ) as ts,
        ):
            current = await refresh_tenant_grants(ctx, ts, platform_session=ps, now=deps.clock())
            if base is not None:
                latest = await analysis_service.proposal_input(current, ts, canvas_id, base)
                changed = latest != (catalog, anchor, vocabulary) or current.grants.policy_version != policy_version
            else:
                snapshot = await analysis_service.analysis_snapshot(
                    current, ts, canvas_id, token=token, box=secret_box, clock=deps.clock
                )
                changed = snapshot != (catalog, receipt)
            if changed:
                raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "画布或权限已变更")

    turn = AnalysisTurn(
        intent,
        catalog,
        receipt.facts if receipt else None,
        recheck,
        retry_limit=retry_limit,
        anchor=anchor,
        anchor_port=base.anchor_port if base else None,
        department_field=vocabulary.department_ref if vocabulary else None,
    )
    if base is not None:
        await analysis_service.node_input(fresh, tenant, base, turn, secret_box, settings)
    return AnalysisChat(
        turn=turn,
        base=base,
        comparison=comparison,
        aliases=receipt.aliases if receipt else (),
        groups=receipt.groups if receipt else (),
    )
