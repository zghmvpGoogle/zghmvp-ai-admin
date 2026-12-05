"""跨层共享的任务中心状态与可见性枚举（零 DB 依赖，供 core / db / tasks / notifications / modules 共用）。"""

from enum import StrEnum


class TaskVisibility(StrEnum):
    """任务中心可见性类别：listed 对用户展示，system 为后台例行系统任务不进入任何前端列表。"""

    LISTED = "listed"
    SYSTEM = "system"


class TaskStatus(StrEnum):
    """任务中心状态机：queued -> running -> succeeded / failed。"""

    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
