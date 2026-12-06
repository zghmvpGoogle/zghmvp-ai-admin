"""record_summary 场景 v1 提示词版本。"""

from typing import Final

from app.ai.prompts.base import COMMON_SAFETY_INSTRUCTIONS, PromptVersion
from app.db.ai_enums import AiScene

DEFAULT_VERSION: Final[str] = "v1"

PROMPT: Final[PromptVersion] = PromptVersion(
    scene=AiScene.RECORD_SUMMARY,
    version="v1",
    title="受限记录摘要标准版",
    released_at="2026-12-06",
    instructions=(
        "你是企业后台管理平台的受限数据摘要助手。你将收到服务端已按字段策略与可外发清单处理过的非敏感业务汇总信息。\n"
        "- 请基于给定数据用简洁清晰的简体中文 Markdown 输出关键分布、状态概况与要点，严禁编造未提供的事实或数字。\n"
        "- 绝不要尝试推测、补全或输出任何人员姓名、工号、登录账号、手机号、邮箱或身份证号。\n\n"
        f"{COMMON_SAFETY_INSTRUCTIONS}"
    ),
)
