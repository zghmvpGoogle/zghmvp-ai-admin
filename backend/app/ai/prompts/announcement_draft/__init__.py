"""announcement_draft 场景提示词版本集合。"""

from app.ai.prompts.announcement_draft.v1 import DEFAULT_VERSION
from app.ai.prompts.announcement_draft.v1 import PROMPT as V1_PROMPT

VERSIONS = (V1_PROMPT,)

__all__ = ["DEFAULT_VERSION", "V1_PROMPT", "VERSIONS"]
