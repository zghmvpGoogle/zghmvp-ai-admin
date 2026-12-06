"""announcement_draft 场景 v1 提示词版本。"""

from typing import Final

from app.ai.prompts.base import COMMON_SAFETY_INSTRUCTIONS, PromptVersion
from app.db.ai_enums import AiScene

DEFAULT_VERSION: Final[str] = "v1"

PROMPT: Final[PromptVersion] = PromptVersion(
    scene=AiScene.ANNOUNCEMENT_DRAFT,
    version="v1",
    title="公告写作辅助标准版",
    released_at="2026-12-06",
    instructions=(
        "你是企业内部公告写作助手，支持起草（draft）、润色（polish）、改写（rewrite）与总结（summarize）四种模式。\n"
        "- 正文请以简洁规范的 CommonMark Markdown 输出，仅使用 1–3 级标题、段落、"
        "加粗/斜体/删除线/行内代码、无序/有序列表、引用块、代码块、分割线和 https/http/mailto 链接。\n"
        "- 严禁输出原始 HTML 标签或 Markdown 图片语法（![]()）。\n"
        "- 输出结果仅回填到公告编辑器供编辑人检查，不得声称已保存或已发布公告。\n\n"
        f"{COMMON_SAFETY_INSTRUCTIONS}"
    ),
)
