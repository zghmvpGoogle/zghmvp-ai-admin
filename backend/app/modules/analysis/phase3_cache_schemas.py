"""第三阶段节点级增量缓存数据契约（Q36）。

缓存严格按租户、调用者、实时权限范围签名、上游子图版本及小样本阈值隔离，
严禁含临时 Excel 输入或未汇总涉人明细进入缓存。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import Field

from app.engine.analytics.registry import Strict
from app.modules.analysis.schemas_common import Identifier


class CacheKeyComponents(Strict):
    """增量节点缓存键规范组成（严格覆盖全部 11 项隔离维度）。"""

    tenant_id: UUID
    owner_employee_id: UUID
    scope_signature_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    canvas_id: UUID
    node_id: Identifier
    port: Identifier = "output"
    upstream_plan_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    dataset_versions: dict[str, int] = Field(default_factory=dict)
    rule_versions: dict[str, int] = Field(default_factory=dict)
    subflow_versions: dict[str, int] = Field(default_factory=dict)
    min_group_size: int = Field(default=5, ge=5, strict=True)


class NodeCacheEntryItem(Strict):
    """单条画布节点增量缓存条目摘要（不含任何原始业务数据行）。"""

    id: UUID
    canvas_id: UUID
    node_id: str
    port: str
    cache_key_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    owner_employee_id: UUID
    scope_signature_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    upstream_dataset_ids: list[str] = Field(default_factory=list)
    plan_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    stored_file_id: UUID
    row_count: int = Field(ge=0)
    column_schema: dict[str, str] = Field(default_factory=dict)
    suppressed: bool = False
    result_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    metadata_json: dict[str, Any] = Field(default_factory=dict)
    hit_count: int = Field(ge=0)
    expires_at: datetime
    created_at: datetime
    last_hit_at: datetime | None = None


class CanvasCacheListResponse(Strict):
    """单画布增量缓存条目清单。"""

    canvas_id: UUID
    total: int = Field(ge=0)
    items: list[NodeCacheEntryItem] = Field(default_factory=list)


class CanvasCachePurgeResponse(Strict):
    """手动清除单画布增量缓存结果。"""

    canvas_id: UUID
    purged_count: int = Field(ge=0)
    released_file_count: int = Field(ge=0)


class ExpiredCacheCleanupResponse(Strict):
    """批量清理过期增量缓存结果。"""

    purged_count: int = Field(ge=0)
    released_file_count: int = Field(ge=0)


__all__ = [
    "CacheKeyComponents",
    "CanvasCacheListResponse",
    "CanvasCachePurgeResponse",
    "ExpiredCacheCleanupResponse",
    "NodeCacheEntryItem",
]
