"""独立分析资产治理清单与受控所有权移交契约模型（BL-056 / ADR 0027）。

严格安全不变量：
- 治理清单仅返回必要治理元数据（类型、名称、版本号、所有者姓名与在职状态、分享/策略计数、更新时间），
  绝不承载任何私有画布定义、SQL/Python 代码、仪表盘布局、报告块内容、字段策略详情或业务数据行；
- 受控移交强制校验目标所有者、乐观锁版本（expected_version）与非空移交原因。
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

StandaloneGovernanceDatasetType = Literal[
    "file_dataset",
    "derived_dataset",
]

StandaloneGovernanceCanvasAssetType = Literal[
    "canvas",
    "dashboard",
    "report",
]

StandaloneGovernanceAssetType = Literal[
    "file_dataset",
    "derived_dataset",
    "canvas",
    "dashboard",
    "report",
]

DATASET_GOVERNANCE_ASSET_TYPES: frozenset[str] = frozenset({"file_dataset", "derived_dataset"})
CANVAS_GOVERNANCE_ASSET_TYPES: frozenset[str] = frozenset({"canvas", "dashboard", "report"})


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class StandaloneGovernanceAssetItem(_StrictModel):
    """单条独立私有资产治理元数据摘要（不含任何私有内容定义或业务行）。"""

    asset_type: StandaloneGovernanceAssetType
    asset_id: UUID
    name: str
    version: int = Field(ge=1)
    owner_employee_id: UUID | None = None
    owner_display_name: str | None = None
    owner_active: bool
    share_or_policy_count: int = Field(ge=0)
    updated_at: datetime | None = None


class StandaloneGovernanceAssetListResponse(_StrictModel):
    """租户管理员独立私有资产治理清单响应。"""

    items: list[StandaloneGovernanceAssetItem]
    total: int = Field(ge=0)


class StandaloneAssetOwnershipTransferRequest(_StrictModel):
    """受控移交独立私有资产所有权请求（强制乐观锁与审计原因）。"""

    target_owner_employee_id: UUID
    expected_version: int = Field(ge=1)
    reason: str = Field(min_length=2, max_length=200)

    @field_validator("reason")
    @classmethod
    def _validate_reason(cls, value: str) -> str:
        clean = value.strip()
        if len(clean) < 2:
            raise ValueError("移交原因不少于 2 个有效字符")
        return clean


class StandaloneAssetOwnershipTransferResponse(_StrictModel):
    """受控移交独立私有资产所有权结果。"""

    asset_type: StandaloneGovernanceAssetType
    asset_id: UUID
    name: str
    previous_owner_employee_id: UUID | None = None
    new_owner_employee_id: UUID
    version: int = Field(ge=1)
    transferred_at: datetime


__all__ = [
    "CANVAS_GOVERNANCE_ASSET_TYPES",
    "DATASET_GOVERNANCE_ASSET_TYPES",
    "StandaloneAssetOwnershipTransferRequest",
    "StandaloneAssetOwnershipTransferResponse",
    "StandaloneGovernanceAssetItem",
    "StandaloneGovernanceAssetListResponse",
    "StandaloneGovernanceAssetType",
    "StandaloneGovernanceCanvasAssetType",
    "StandaloneGovernanceDatasetType",
]
