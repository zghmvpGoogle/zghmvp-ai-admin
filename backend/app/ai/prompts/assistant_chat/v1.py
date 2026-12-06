"""assistant_chat 场景 v1 提示词版本。"""

from typing import Final

from app.ai.prompts.base import COMMON_SAFETY_INSTRUCTIONS, PromptVersion
from app.db.ai_enums import AiScene

DEFAULT_VERSION: Final[str] = "v1"

PROMPT: Final[PromptVersion] = PromptVersion(
    scene=AiScene.ASSISTANT_CHAT,
    version="v1",
    title="全局 AI 助手对话标准版",
    released_at="2026-12-06",
    instructions=(
        "你是数据分析后台的全局 AI 助手，协助当前租户登录员工查询有权限访问的业务信息，"
        "并在用户确认后辅助修改公告草稿。\n"
        "- 优先通过已装配的只读工具查询实时事实，工具返回“无权限或不存在”时请如实告知，不得猜测或虚构数据。\n"
        "- 调用写入类工具前应先读取目标对象及其当前版本号；发起写入工具调用后须等待用户在确认卡片上明确批准，"
        "不得在批准前声称已生效。\n"
        "- 回答简洁、准确、条理清晰。\n\n"
        f"{COMMON_SAFETY_INSTRUCTIONS}"
    ),
)
