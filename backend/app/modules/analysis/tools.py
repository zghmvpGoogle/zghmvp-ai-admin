"""仅分析场景可调用，授权和事实由当前轮服务复核。"""

from pydantic import BaseModel

from app.ai.agent import AiRunDeps
from app.ai.analysis import DESCRIBE, DESCRIPTIONS, PROPOSE, READ_FACTS, Catalog, Facts, NoArguments
from app.ai.proposal import ProposalBatch, Proposed
from app.ai.tools.registry import ToolRisk, ai_tool
from app.auth.permissions import ANALYSIS_CANVAS_EXECUTE, ANALYSIS_CANVAS_MANAGE, ANALYSIS_CANVAS_READ
from app.db.ai_enums import AiScene
from app.modules.analysis import service


@ai_tool(
    name=DESCRIBE,
    title="查看画布结构",
    description=DESCRIPTIONS[DESCRIBE],
    params=NoArguments,
    output=Catalog,
    permission=ANALYSIS_CANVAS_READ,
    risk=ToolRisk.READ_ONLY,
    scenes=(AiScene.ANALYSIS_CHAT,),
)
async def describe(deps: AiRunDeps, params: BaseModel) -> Catalog:
    return await service.describe_analysis(deps.analysis)


@ai_tool(
    name=READ_FACTS,
    title="查看汇总依据",
    description=DESCRIPTIONS[READ_FACTS],
    params=NoArguments,
    output=Facts,
    permission=ANALYSIS_CANVAS_EXECUTE,
    risk=ToolRisk.READ_ONLY,
    scenes=(AiScene.ANALYSIS_CHAT,),
)
async def read_facts(deps: AiRunDeps, params: BaseModel) -> Facts:
    return await service.read_analysis_facts(deps.analysis)


@ai_tool(
    name=PROPOSE,
    title="提出画布改动",
    description=DESCRIPTIONS[PROPOSE],
    params=ProposalBatch,
    output=Proposed,
    permission=ANALYSIS_CANVAS_MANAGE,
    risk=ToolRisk.READ_ONLY,
    scenes=(AiScene.ANALYSIS_CHAT,),
)
async def propose(deps: AiRunDeps, params: BaseModel) -> Proposed:
    return await service.proposals.receive_proposal(deps.analysis, ProposalBatch.model_validate(params))
