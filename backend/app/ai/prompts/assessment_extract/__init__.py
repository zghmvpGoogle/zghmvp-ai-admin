"""assessment_extract 场景提示词版本集合。"""

from app.ai.prompts.assessment_extract.v1 import DEFAULT_VERSION
from app.ai.prompts.assessment_extract.v1 import PROMPT as V1_PROMPT

VERSIONS = (V1_PROMPT,)

__all__ = ["DEFAULT_VERSION", "V1_PROMPT", "VERSIONS"]
