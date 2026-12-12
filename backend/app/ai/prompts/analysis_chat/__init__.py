"""分析对话提示词版本。"""

from app.ai.prompts.analysis_chat import v1, v2

DEFAULT_VERSION = v2.PROMPT.version
VERSIONS = (v1.PROMPT, v2.PROMPT)

__all__ = ["DEFAULT_VERSION", "VERSIONS"]
