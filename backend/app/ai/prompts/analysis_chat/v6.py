"""分析提案、节点助手、有界自主探索、自然语言条件规划与规则映射推荐提示词（v6）。"""

from app.ai.prompts.analysis_chat import v5
from app.ai.prompts.base import COMMON_SAFETY_INSTRUCTIONS, PromptVersion
from app.db.ai_enums import AiScene

_V5_BODY = v5.PROMPT.instructions.removesuffix(f"\n\n{COMMON_SAFETY_INSTRUCTIONS}")

PROMPT = PromptVersion(
    scene=AiScene.ANALYSIS_CHAT,
    version="v6",
    title="画布问答、自然语言条件提案、自主探索规划与业务规则映射推荐",
    released_at="2026-12-17",
    instructions=(
        f"{_V5_BODY}\n\n"
        "当输入包含 source 为 rule_recommend_context 的标准化值映射推荐请求时，"
        "仅调用 final_result 输出结构化值映射候选："
        "所有待合并原始值必须严格引用输入 samples 中已提供的 V 代号（source_codes），"
        "严禁编造未出现的代号或推断不存在的业务值；"
        "仅合并明确的拼写变体、大小写差异、简称或同义别称，"
        "并按 mapping_style 给出清晰规范的简体中文 target 与简短 rationale；"
        "语义不同或本已唯一的取值不要强行合并；所有候选仅作人工审核参考，不得声称已自动生效。\n\n"
        f"{COMMON_SAFETY_INSTRUCTIONS}"
    ),
)
