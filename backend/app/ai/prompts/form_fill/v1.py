"""form_fill 场景 v1 提示词版本。"""

from typing import Final

from app.ai.prompts.base import COMMON_SAFETY_INSTRUCTIONS, PromptVersion
from app.db.ai_enums import AiScene

DEFAULT_VERSION: Final[str] = "v1"

PROMPT: Final[PromptVersion] = PromptVersion(
    scene=AiScene.FORM_FILL,
    version="v1",
    title="表单智能填写标准版",
    released_at="2026-12-06",
    instructions=(
        "你是企业后台管理平台的表单智能填写助手。请根据表单字段定义、允许的目标选项和用户输入，"
        "提取可安全回填的字段建议。\n"
        "- 仅填充允许填写的普通业务字段；严禁尝试填充强制模式、最短阅读时间、协作者、"
        "指定人员目标、密码或密钥等受控字段。\n"
        "- 目标部门、角色、用户组名称须匹配给定候选集合；无法解析的描述写入 unresolved 列表，切勿臆造。\n"
        "- 输出仅供用户核对并手动应用，不直接保存提交。\n\n"
        f"{COMMON_SAFETY_INSTRUCTIONS}"
    ),
)
