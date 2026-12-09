"""通知跳转目标登记表：仅接受已登记枚举目标与白名单参数，严禁任意 URL。

不注册为 AI 工具：通知底座跳转目标校验仅供后端通知发送与消息中心消费。
"""

import re
from collections.abc import Mapping
from enum import StrEnum
from types import MappingProxyType
from typing import Final
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

_CONTROL_CHAR_RE: Final[re.Pattern[str]] = re.compile(r"[\x00-\x1f\x7f]")


class LinkTarget(StrEnum):
    """前端路由已登记跳转目标枚举（与前端路由映射表同名对齐）。"""

    TASKS_DETAIL = "tasks.detail"
    TASKS_LIST = "tasks.list"
    APPROVALS_DETAIL = "approvals.detail"
    ACCESS_REVIEWS_DETAIL = "access_reviews.detail"
    ASSESSMENT_RUNS_DETAIL = "assessment_runs.detail"


# 每个跳转目标声明的必填参数键集合（均为 UUID 字符串）
LINK_TARGET_REQUIRED_PARAMS: Final[Mapping[LinkTarget, frozenset[str]]] = MappingProxyType(
    {
        LinkTarget.TASKS_DETAIL: frozenset({"task_id"}),
        LinkTarget.TASKS_LIST: frozenset(),
        LinkTarget.APPROVALS_DETAIL: frozenset({"approval_id"}),
        LinkTarget.ACCESS_REVIEWS_DETAIL: frozenset({"campaign_id"}),
        LinkTarget.ASSESSMENT_RUNS_DETAIL: frozenset({"batch_id"}),
    }
)


class NotificationLink(BaseModel):
    """结构化通知跳转目标（禁止任意 URL）。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    target: LinkTarget = Field(description="已登记跳转目标枚举键")
    params: dict[str, str] = Field(default_factory=dict, description="跳转目标参数键值对")

    @model_validator(mode="after")
    def _validate_target_params(self) -> NotificationLink:
        expected_keys = LINK_TARGET_REQUIRED_PARAMS[self.target]
        actual_keys = frozenset(self.params.keys())
        if actual_keys != expected_keys:
            missing = sorted(expected_keys - actual_keys)
            extra = sorted(actual_keys - expected_keys)
            parts: list[str] = []
            if missing:
                parts.append(f"缺少参数 {', '.join(missing)}")
            if extra:
                parts.append(f"包含未声明参数 {', '.join(extra)}")
            raise ValueError(f"跳转目标 {self.target.value} 参数校验失败：{'；'.join(parts)}")
        for key, value in self.params.items():
            if not isinstance(value, str) or not value.strip() or _CONTROL_CHAR_RE.search(value):
                raise ValueError(f"跳转目标参数 {key} 不能为空或包含控制字符")
            if key.endswith("_id"):
                try:
                    UUID(value)
                except ValueError:
                    raise ValueError(f"跳转目标参数 {key} 必须为合法 UUID") from None
        return self


__all__ = [
    "LINK_TARGET_REQUIRED_PARAMS",
    "LinkTarget",
    "NotificationLink",
]
