"""分析对话提示词版本。"""

from app.ai.prompts.analysis_chat import v1, v2, v3, v4, v5, v6, v7, v8

DEFAULT_VERSION = v8.PROMPT.version
VERSIONS = (v1.PROMPT, v2.PROMPT, v3.PROMPT, v4.PROMPT, v5.PROMPT, v6.PROMPT, v7.PROMPT, v8.PROMPT)

__all__ = ["DEFAULT_VERSION", "VERSIONS"]
