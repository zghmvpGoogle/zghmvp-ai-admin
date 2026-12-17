"""分析模块共享基础类型与派生数据集绑定契约（供 schemas 与二期子契约共用，无环依赖）。"""

from __future__ import annotations

from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.db.tenant.analysis import AnalysisDerivedRefreshMode, AnalysisReportMode, AnalysisRuleKind
from app.engine.analytics.registry import FieldName, Strict

Identifier = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,62}$")]
Name = Annotated[str, Field(min_length=1, max_length=80)]
ProjectDescription = Annotated[str, Field(max_length=255)]
Classification = Literal["dimension", "measure"]


class FieldMeta(Strict):
    """字段元数据：分离物理列标识、稳定字段标识、显示名称与分析角色（ADR 0024 第二节）。"""

    field_id: FieldName
    label: Annotated[str, Field(min_length=1, max_length=80)]
    role: Classification


class DerivedBinding(BaseModel):
    """显式派生数据集定义载荷（存入 AnalysisDataset.definition.derived，Q14/Q15）。"""

    model_config = ConfigDict(extra="forbid")
    columns: dict[FieldName, Classification] = Field(min_length=1, max_length=64)
    field_metadata: dict[FieldName, FieldMeta] = Field(default_factory=dict, max_length=64)
    snapshot_version: int = Field(default=1, ge=1)
    source_canvas_id: UUID | None = None
    source_canvas_version: int = Field(default=1, ge=1)
    source_node_id: Identifier
    source_port: Identifier
    total_rows: int = Field(default=0, ge=0)
    refresh_mode: AnalysisDerivedRefreshMode = AnalysisDerivedRefreshMode.MANUAL
    upstream_dataset_ids: list[UUID] = Field(default_factory=list)
    rule_versions: dict[str, list[int]] = Field(default_factory=dict)
    plan_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @field_validator("rule_versions", mode="after")
    @classmethod
    def _validate_rule_versions(cls, value: dict[str, list[int]]) -> dict[str, list[int]]:
        normalized: dict[str, list[int]] = {}
        for key, vers in value.items():
            if not key.strip():
                raise ValueError("rule_versions 键不能为空")
            if not vers:
                raise ValueError(f"rule_versions[{key}] 版本列表不能为空")
            for item in vers:
                if isinstance(item, bool) or item < 1:
                    raise ValueError(f"rule_versions[{key}] 版本号必须为正整数")
            normalized[key] = sorted(set(vers))
        return dict(sorted(normalized.items()))

    @model_validator(mode="after")
    def validate_derived_binding(self) -> Self:
        if "suppressed" in self.columns or "persons" in self.columns:
            raise ValueError("派生数据集字段与保护标记冲突")
        if self.field_metadata:
            if not set(self.field_metadata).issubset(self.columns):
                raise ValueError("字段元数据引用了未声明的列")
            seen_ids: set[str] = set()
            for col, meta in self.field_metadata.items():
                if meta.role != self.columns[col]:
                    raise ValueError("字段元数据角色必须与列分类一致")
                if meta.field_id in seen_ids:
                    raise ValueError("稳定字段标识不能重复")
                seen_ids.add(meta.field_id)
        return self


__all__ = [
    "AnalysisDerivedRefreshMode",
    "AnalysisReportMode",
    "AnalysisRuleKind",
    "Classification",
    "DerivedBinding",
    "FieldMeta",
    "Identifier",
    "Name",
    "ProjectDescription",
]
