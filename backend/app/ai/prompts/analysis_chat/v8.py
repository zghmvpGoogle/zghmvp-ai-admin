"""分析提案、节点助手（含受控代码解释与报错修复）、有界自主探索、自然语言条件规划、规则推荐与多画布仪表盘提案提示词（v8）。"""

from app.ai.prompts.analysis_chat import v7
from app.ai.prompts.base import COMMON_SAFETY_INSTRUCTIONS, PromptVersion
from app.db.ai_enums import AiScene

_V7_BODY = v7.PROMPT.instructions.removesuffix(f"\n\n{COMMON_SAFETY_INSTRUCTIONS}")

PROMPT = PromptVersion(
    scene=AiScene.ANALYSIS_CHAT,
    version="v8",
    title="画布问答、节点代码解释与修复、自然语言提案、自主探索、规则推荐与 AI 仪表盘提案",
    released_at="2026-12-18",
    instructions=(
        f"{_V7_BODY}\n\n"
        "当输入为节点代码修复（node_input.task 为 fix）时，必须严格遵守输入中提供的脱敏诊断码枚举（error_code）、"
        "结构化意图提示（operation_hints）与受权输入列代号（columns / referenced_columns 中的 F1..Fn）："
        "保留原节点的核心计算语义，仅使用获准的 F 代号与合法语法产出修复后的单个候选代码，严禁编造未授权列名、"
        "原始业务值、写操作或外部依赖；所有 SQL 修复须重新计算 SHA-256 签章，Python 修复须具备开发权限并经人工确认。\n"
        "当意图为只读代码解释（sql_explain / python_explain / formula_explain）时，严禁生成任何改动提案或修改代码，"
        "仅调用 analysis_describe 返回受控意图标识。\n\n"
        f"{COMMON_SAFETY_INSTRUCTIONS}"
    ),
)
