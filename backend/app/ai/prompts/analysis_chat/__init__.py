"""分析对话提示词版本。"""

from app.ai.prompts.analysis_chat import v1, v2, v3, v4, v5, v6

DEFAULT_VERSION = v6.PROMPT.version
VERSIONS = (v1.PROMPT, v2.PROMPT, v3.PROMPT, v4.PROMPT, v5.PROMPT, v6.PROMPT)

__all__ = ["DEFAULT_VERSION", "VERSIONS"]
