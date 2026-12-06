"""公告状态与版本状态枚举（平台库与租户库共用，严禁两库模型互导）。"""

from enum import StrEnum


class AnnouncementStatus(StrEnum):
    """公告主记录状态枚举。"""

    DRAFT = "draft"
    PUBLISHED = "published"
    REVOKED = "revoked"


class AnnouncementVersionStatus(StrEnum):
    """公告版本快照状态枚举。"""

    SCHEDULED = "scheduled"
    PUBLISHING = "publishing"
    ACTIVE = "active"
    SUPERSEDED = "superseded"
    REVOKED = "revoked"


__all__ = [
    "AnnouncementStatus",
    "AnnouncementVersionStatus",
]
