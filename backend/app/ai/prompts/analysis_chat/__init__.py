"""分析对话提示词版本。"""

from app.ai.prompts.analysis_chat.v1 import DEFAULT_VERSION, PROMPT

VERSIONS = (PROMPT,)

__all__ = ["DEFAULT_VERSION", "VERSIONS"]
