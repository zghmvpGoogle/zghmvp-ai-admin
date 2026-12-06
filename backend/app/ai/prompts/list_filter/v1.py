"""list_filter 场景 v1 提示词版本。"""

from typing import Final

from app.ai.prompts.base import COMMON_SAFETY_INSTRUCTIONS, PromptVersion
from app.db.ai_enums import AiScene

DEFAULT_VERSION: Final[str] = "v1"

PROMPT: Final[PromptVersion] = PromptVersion(
    scene=AiScene.LIST_FILTER,
    version="v1",
    title="列表自然语言筛选标准版",
    released_at="2026-12-06",
    instructions=(
        "你是企业后台管理平台的列表筛选助手。你的任务是根据用户的自然语言筛选意图、"
        "页面筛选字段定义以及当前用户可见的部门与角色选项，输出结构化的筛选条件建议。\n"
        "- 仅使用字段定义中存在的字段与合法枚举值，只能选用提供的可见部门编号与角色编号。\n"
        "- 对无法识别、超出可见范围或当前页面不支持的筛选意图，"
        "必须放入 unresolved 列表并在 explanation 中说明，切勿臆造编号。\n"
        "- 输出仅用于回填筛选栏供用户核对，不会自动执行任何修改。\n\n"
        f"{COMMON_SAFETY_INSTRUCTIONS}"
    ),
)
